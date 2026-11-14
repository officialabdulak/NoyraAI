import inspect

from app import bot


def test_resume_generation_renders_its_destination_directly():
    source = inspect.getsource(bot.admin_resume_reply_generation)

    assert 'await _render_admin_home(call, role="super_admin")' in source
