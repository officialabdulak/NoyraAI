import asyncio

from app import batch_generator


def test_batch_reports_successes_before_chunk_finishes_and_bounds_concurrency(monkeypatch):
    active_chunks = 0
    peak_chunks = 0
    finished_chunks = set()
    callback_indices = []

    async def fake_process_chunk(
        *,
        telegram_id,
        chunk,
        role,
        raid_reader_mode=False,
        on_item_done=None,
    ):
        nonlocal active_chunks, peak_chunks
        chunk_start = chunk[0][0]
        active_chunks += 1
        peak_chunks = max(peak_chunks, active_chunks)
        try:
            results = {}
            for index, _item in chunk:
                result = f"reply-{index}"
                if on_item_done is not None:
                    await on_item_done(index, result, None)
                    assert chunk_start not in finished_chunks
                results[index] = result
                await asyncio.sleep(0.01)
            return results
        finally:
            active_chunks -= 1
            finished_chunks.add(chunk_start)

    monkeypatch.setattr(batch_generator, "_process_chunk", fake_process_chunk)

    async def on_done(index, generated, error):
        assert error is None
        assert generated == f"reply-{index}"
        callback_indices.append(index)

    async def run():
        return await batch_generator.generate_replies_batch(
            telegram_id=123,
            items=[{"tweet_id": str(i)} for i in range(25)],
            role="user",
            concurrency=2,
            on_done=on_done,
        )

    results = asyncio.run(run())

    assert results == [f"reply-{i}" for i in range(25)]
    assert sorted(callback_indices) == list(range(25))
    assert len(callback_indices) == len(set(callback_indices))
    assert 1 < peak_chunks <= 2
