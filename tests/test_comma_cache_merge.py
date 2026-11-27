import json
import multiprocessing

from proofix.commas import CommaCache


def _add_and_save(path, key, barrier):
    cache = CommaCache(path)
    cache.data[key] = {"text": "x", "confidence": 1.0, "reason": ""}
    barrier.wait()
    cache.save()


def test_concurrent_saves_keep_both_entries(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    path = tmp_path / "commas.json"
    for n in range(20):
        barrier = ctx.Barrier(2)
        procs = [ctx.Process(target=_add_and_save, args=(path, f"{n}-{who}", barrier))
                 for who in "ab"]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
            assert p.exitcode == 0
        assert {f"{n}-a", f"{n}-b"} <= set(json.loads(path.read_text()))
