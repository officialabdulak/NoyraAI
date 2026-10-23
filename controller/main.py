"""Independent minimal Telegram controller. Deploy to a SECOND Railway service.

Requires its OWN Telegram bot token to avoid conflicting pollers. This service
remains active while the primary Railway deployment is stopped.
"""
import asyncio
import os
import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from app.railway_control import stop_main, start_main

router=Router()

def admins():
    return {int(x) for x in os.environ.get('SUPER_ADMIN_IDS','').replace(';',',').split(',') if x.strip().isdigit()}

def panel():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='Status',callback_data='control:status')],
        [InlineKeyboardButton(text='Maintenance ON',callback_data='control:maintenance')],
        [InlineKeyboardButton(text='STOP Railway',callback_data='control:stop')],
        [InlineKeyboardButton(text='TURN ON Railway',callback_data='control:start')],
        [InlineKeyboardButton(text='Resume AI',callback_data='control:ai_resume')],
    ])

async def execute(action: str):
    db=await asyncpg.connect(os.environ['DATABASE_URL'])
    try:
        if action in ('maintenance','stop','start'):
            value={'maintenance':'maintenance','stop':'stopped','start':'active'}[action]
            await db.execute("INSERT INTO bot_settings(key,value) VALUES('system_mode',$1) ON CONFLICT(key) DO UPDATE SET value=$1,updated_at=now()",value)
        elif action=='ai_resume':
            await db.execute("INSERT INTO bot_settings(key,value) VALUES('ai_generation_paused','false') ON CONFLICT(key) DO UPDATE SET value='false',updated_at=now()")
        if action=='stop':
            await stop_main()
        if action=='start':
            await start_main()
        mode=await db.fetchval("SELECT value FROM bot_settings WHERE key='system_mode'") or 'active'
        ai=await db.fetchval("SELECT value FROM bot_settings WHERE key='ai_generation_paused'") or 'false'
        return f'Korvex status: {mode.upper()}\nAI paused: {ai}'
    finally:
        await db.close()

@router.message(Command('start','system','status','maintenance','stop','turn_on','ai_resume'))
async def commands(message:Message):
    if not message.from_user or message.from_user.id not in admins():
        return
    cmd=(message.text or '/status').split()[0].split('@')[0]
    action={'/start':'status','/system':'status','/status':'status','/maintenance':'maintenance','/stop':'stop','/turn_on':'start','/ai_resume':'ai_resume'}.get(cmd,'status')
    try:
        await message.answer(await execute(action),reply_markup=panel())
    except Exception:
        await message.answer('Control action failed. Check controller logs; system state may require reconciliation.',reply_markup=panel())

@router.callback_query(F.data.startswith('control:'))
async def buttons(callback:CallbackQuery):
    if not callback.from_user or callback.from_user.id not in admins():
        await callback.answer('Unauthorized',show_alert=True)
        return
    action=callback.data.split(':')[-1]
    if action not in {'status','maintenance','stop','start','ai_resume'}:
        await callback.answer('Unknown action',show_alert=True)
        return
    try:
        result=await execute(action)
        await callback.message.edit_text(result,reply_markup=panel())
        await callback.answer()
    except Exception:
        await callback.answer('Action failed; check controller logs.',show_alert=True)

async def main():
    token=os.environ['CONTROL_BOT_TOKEN']
    if token == os.environ.get('BOT_TOKEN'):
        raise RuntimeError('Controller token must differ from primary bot token')
    bot=Bot(token)
    dp=Dispatcher()
    dp.include_router(router)
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()

if __name__=='__main__':
    asyncio.run(main())
