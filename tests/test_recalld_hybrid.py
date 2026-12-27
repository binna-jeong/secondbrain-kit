"""2026-10-20 sb_recalld 하이브리드(키워드+벡터 결합 → 한국어 재순위 섞기) 계약.
모델·Chroma 없이 가짜 객체로 순서·판정·폴백만 본다."""

import json
import os
import random
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import sb_recalld  # noqa: E402


class FuseTests(unittest.TestCase):
    def test_scores_normalized_by_max_and_weighted(self) -> None:
        # 이전 방식(최소 0 정규화). 키워드 1위(a)는 벡터에 없고, 벡터 1위(b)는 키워드 2위.
        with patch.object(sb_recalld, 'FUSE_NORM', 'zero'):
            order = sb_recalld.fuse([('a', 10.0), ('b', 5.0)], [('b', 0.8), ('c', 0.4)], lex_weight=0.3)
        # a = .3*1.0 = .30, b = .3*.5 + .7*1.0 = .85, c = .7*.5 = .35
        self.assertEqual(order, ['b', 'c', 'a'])

    def test_minmax_keeps_keyword_top_above_vector_tail(self) -> None:
        # 기본(min-max): 후보 안 최저점은 0이 돼, 벡터 꼴찌(c)가 키워드 1위(a)를 넘지 못한다.
        order = sb_recalld.fuse([('a', 10.0), ('b', 5.0)], [('b', 0.8), ('c', 0.4)], lex_weight=0.3)
        # a = .3*1 = .30, b = .3*0 + .7*1 = .70, c = 0
        self.assertEqual(order, ['b', 'a', 'c'])

    def test_keyword_heavy_weight_flips_order(self) -> None:
        order = sb_recalld.fuse([('a', 10.0), ('b', 5.0)], [('b', 0.8), ('c', 0.4)], lex_weight=0.9)
        self.assertEqual(order[0], 'a')

    def test_empty_side_and_ties_are_stable(self) -> None:
        self.assertEqual(sb_recalld.fuse([], [(2, 0.5), (1, 0.5)]), [1, 2])
        self.assertEqual(sb_recalld.fuse([(3, 1.0)], []), [3])


class FakeModel:
    def __init__(self, scores):
        self.scores = scores
        self.pairs = None

    def predict(self, pairs, batch_size=16):
        self.pairs = pairs
        return self.scores


def reranker(model):
    r = sb_recalld.Reranker.__new__(sb_recalld.Reranker)
    r.model, r.error = model, None
    return r


class RerankerTests(unittest.TestCase):
    def test_blends_fused_rank_with_reranker_rank(self) -> None:
        # 재순위기는 마지막 후보(4)를 1위로 본다. 섞으면 4는 결합 1위(1)와 동점 근처로 올라오되
        # 결합 순위를 완전히 버리지 않는다: 1 = 1/11+1/14, 4 = 1/14+1/11 → 동점은 결합 순위 앞쪽(1)이 이긴다.
        model = FakeModel([0.1, 0.2, 0.3, 0.9])
        out = reranker(model).order('q', [1, 2, 3, 4], ['t1', 't2', 't3', 't4'])
        self.assertEqual(out[:2], [1, 4])
        self.assertEqual(sorted(out), [1, 2, 3, 4])
        self.assertEqual(model.pairs[0], ('q', 't1'))

    def test_strong_agreement_keeps_order(self) -> None:
        out = reranker(FakeModel([0.9, 0.5, 0.1])).order('q', [7, 8, 9], ['a', 'b', 'c'])
        self.assertEqual(out, [7, 8, 9])

    def test_no_model_or_single_candidate_returns_none(self) -> None:
        self.assertIsNone(reranker(None).order('q', [1, 2], ['a', 'b']))
        self.assertIsNone(reranker(FakeModel([1.0])).order('q', [1], ['a']))


class ThreadedModel(FakeModel):
    def __init__(self, scores, gate=None):
        super().__init__(scores)
        self.threads, self.gate = [], gate

    def predict(self, pairs, batch_size=16):
        self.threads.append(threading.current_thread().name)
        if self.gate is not None:
            self.gate.wait(5)
        self.pairs = pairs
        return self.scores[:len(pairs)]


class RerankBudgetTests(unittest.TestCase):
    """예측은 전용 스레드 하나에서, 시간 예산 안에 드는 상위 후보만, 앞 예측이 돌고 있으면 기다리지 않는다."""

    def make(self, model, pair_s):
        import concurrent.futures
        r = reranker(model)
        r.pair_s, r.measured, r.busy = pair_s, time.time(), threading.Lock()
        r.worker = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='rerank')
        self.addCleanup(r.worker.shutdown, wait=True)
        return r

    def test_reranks_only_the_head_that_fits_the_budget(self) -> None:
        model = ThreadedModel([0.1, 0.2, 0.9])
        with patch.object(sb_recalld, 'RERANK_BUDGET', 1.5):
            out = self.make(model, 0.5).order('q', [1, 2, 3, 4, 5], ['a', 'b', 'c', 'd', 'e'])
        self.assertEqual(len(model.pairs), 3)                  # 1.5초 / 쌍당 0.5초
        self.assertEqual(sorted(out[:3]), [1, 2, 3])
        self.assertEqual(out[3:], [4, 5])                       # 예산 밖 후보는 결합 순서 그대로
        self.assertTrue(model.threads[0].startswith('rerank'))  # 요청 스레드가 아니라 전용 스레드

    def test_deadline_shrinks_the_head_or_skips(self) -> None:
        model = ThreadedModel([0.1, 0.2, 0.9, 0.4])
        r = self.make(model, 1.0)
        with patch.object(sb_recalld, 'RERANK_BUDGET', 10.0):
            out = r.order('q', list(range(1, 11)), ['t'] * 10, time.perf_counter() + 4.5)
            self.assertEqual(len(model.pairs), 4)              # 남은 4.5초 / 쌍당 1초(0.5초 안에만 부르면 4)
            self.assertEqual(out[4:], list(range(5, 11)))
            self.assertIsNone(r.order('q', [1, 2, 3], ['a', 'b', 'c'], time.perf_counter() - 0.1))
        self.assertEqual(len(model.threads), 1)                 # 마감이 지났으면 예측하지 않는다

    def test_auto_budget_uses_half_the_time_left_to_the_deadline(self) -> None:
        model = ThreadedModel([0.1, 0.2, 0.9, 0.4, 0.3])
        r = self.make(model, 1.0)
        with patch.object(sb_recalld, 'RERANK_BUDGET', None), patch.object(sb_recalld, 'RESPONSE_DEADLINE', 7.0):
            r.order('q', list(range(1, 11)), ['t'] * 10, time.perf_counter() + 9.0)
            self.assertEqual(len(model.pairs), 4)              # 남은 9초의 절반 / 쌍당 1초 (대기 여유 2배)
            r.pair_s = 1.0                                      # 가짜 모델의 실측(거의 0초)을 되돌린다
            r.order('q', list(range(1, 11)), ['t'] * 10)
            self.assertEqual(len(model.pairs), 3)              # 마감을 안 주면 응답 마감(7초)의 절반

    def test_auto_budget_still_reranks_when_slower_than_measured(self) -> None:
        import concurrent.futures

        class Slow(ThreadedModel):
            def predict(self, pairs, batch_size=16):
                clock[0] += 1.2 * len(pairs)                     # 측정(쌍당 1초)보다 20% 느리다
                return super().predict(pairs, batch_size)
        clock = [0.0]
        model = Slow([0.1, 0.9, 0.5])
        r = self.make(model, 1.0)
        real_result = concurrent.futures.Future.result

        def result(fut, timeout=None):                          # 가짜 시계로 대기 한도 안에 끝났는지 본다
            value = real_result(fut, 5)
            if timeout is not None and clock[0] > timeout:
                raise concurrent.futures.TimeoutError
            return value
        with patch.object(sb_recalld, 'RERANK_BUDGET', None), patch.object(concurrent.futures.Future, 'result', result):
            out = r.order('q', [1, 2, 3, 4, 5, 6, 7], ['t'] * 7, time.perf_counter() + 6.5)
        self.assertEqual(len(model.pairs), 3)                  # 남은 6.5초의 절반 / 1초
        self.assertIsNotNone(out)                              # 3.6초 걸려도 대기 한도(남은 6.5초) 안이라 재순위를 쓴다

    def test_budget_setting_parses_auto_and_numbers(self) -> None:
        for raw, want in (('', None), ('auto', None), ('abc', None), ('0', None), ('-1', None), ('4', 4.0), ('1.5', 1.5)):
            with patch.dict(os.environ, {'SB_RECALLD_RERANK_BUDGET': raw}):
                self.assertEqual(sb_recalld._rerank_budget(), want, raw)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('SB_RECALLD_RERANK_BUDGET', None)
            self.assertIsNone(sb_recalld._rerank_budget())

    def test_bench_reports_device_pair_time_and_candidates(self) -> None:
        class Loaded:
            def __init__(self):
                import concurrent.futures
                self.model, self.error, self.backend = object(), None, 'openvino-GPU'
                self.pair_s = getattr(Loaded, 'pair_s_override', 0.05)
                self.worker = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        with patch.object(sb_recalld, 'Reranker', Loaded), patch.object(sb_recalld, 'RERANK_BUDGET', None), \
                patch.object(sb_recalld, 'RESPONSE_DEADLINE', 4.0):
            out = sb_recalld.rerank_bench(timeout=1)
        self.assertEqual((out['ok'], out['backend'], out['pair_ms'], out['candidates'], out['all_s']),
                         (True, 'openvino-GPU', 50, 30, 1.5))    # (4초 − 키워드·벡터 몫 0.5초) / 2 / 0.05 = 35 → 후보 상한 30
        self.assertIn('상위 30개', sb_recalld.bench_line(out))
        with patch.object(sb_recalld, 'Reranker', Loaded), patch.object(sb_recalld, 'RERANK_BUDGET', None), \
                patch.object(sb_recalld, 'RESPONSE_DEADLINE', 4.0):
            Loaded.pair_s_override = 0.1
            slow = sb_recalld.rerank_bench(timeout=1)
        self.assertEqual(slow['candidates'], 17)                # 3.5초 / 2 / 0.1 (대기 여유 2배)
        Loaded.pair_s_override = 0.05
        with patch.object(sb_recalld, 'Reranker', Loaded), patch.object(sb_recalld, 'RERANK_BUDGET', 1.0):
            self.assertEqual(sb_recalld.rerank_bench(timeout=1)['candidates'], 20)   # 고정 예산 1초 / 0.05

    def test_skips_when_not_even_two_candidates_fit(self) -> None:
        model = ThreadedModel([0.5, 0.5])
        with patch.object(sb_recalld, 'RERANK_BUDGET', 1.5):
            self.assertIsNone(self.make(model, 1.0).order('q', [1, 2, 3], ['a', 'b', 'c']))
        self.assertEqual(model.threads, [])

    def test_remeasures_in_the_background_after_the_interval(self) -> None:
        model = ThreadedModel([0.5, 0.5, 0.5])
        r = self.make(model, 1.0)
        r.measured = time.time() - sb_recalld.RERANK_REMEASURE - 1
        with patch.object(sb_recalld, 'RERANK_BUDGET', 1.5):
            self.assertIsNone(r.order('q', [1, 2, 3], ['a', 'b', 'c']))   # 이번 요청은 재순위 없이 답한다
            r.worker.submit(lambda: None).result(5)                       # 뒤에서 잰 예측이 끝날 때까지
            self.assertEqual(model.pairs, [('q', 'a'), ('q', 'b')])        # 두 쌍만 다시 잰다
            self.assertTrue(model.threads[0].startswith('rerank'))
            self.assertLess(r.pair_s, 1.0)                                 # 새 측정값으로 바뀐다
            self.assertIsNotNone(r.order('q', [1, 2, 3], ['a', 'b', 'c']))  # 빨라졌으면 다시 재순위한다

    def test_model_is_exposed_only_after_pair_time_is_measured(self) -> None:
        import types
        r = sb_recalld.Reranker.__new__(sb_recalld.Reranker)
        r.model = r.error = r.backend = r.pair_s = None
        seen = []

        class Encoder:
            fail = False

            def __init__(self, *a, **kw):
                assert sb_recalld.Reranker.predict_lock.locked()   # 생성도 다른 재순위기의 예측과 겹치지 않게 잠금 안에서

            def predict(self, pairs, batch_size=16):
                seen.append(r.model)
                if Encoder.fail:
                    raise RuntimeError('probe failed')
                return [0.0] * len(pairs)
        torch = types.SimpleNamespace(backends=types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: False)),
                                      set_num_threads=lambda n: None)
        fakes = {'torch': torch, 'sentence_transformers': types.SimpleNamespace(CrossEncoder=Encoder)}
        with patch.dict(sys.modules, fakes), patch.object(sb_recalld, '_openvino_gpu', return_value=None):
            r._load()
            self.assertEqual(seen, [None, None])        # 측정 중에는 요청에 모델이 보이지 않는다
            self.assertIsInstance(r.model, Encoder)
            self.assertIsNotNone(r.pair_s)
            self.assertEqual(r.backend, 'torch-cpu')
            Encoder.fail, r.model, r.pair_s = True, None, None
            r._load()
        self.assertIsNone(r.model)                        # 측정이 실패하면 예산 없는 모델을 내놓지 않는다
        self.assertIn('probe failed', r.error)

    def test_does_not_queue_behind_a_running_prediction(self) -> None:
        model = ThreadedModel([0.5, 0.5])
        r = self.make(model, 0.01)
        r.busy.acquire()
        self.assertIsNone(r.order('q', [1, 2], ['a', 'b']))
        r.busy.release()
        self.assertEqual(model.threads, [])

    def test_gives_up_after_twice_the_budget_and_frees_the_slot_later(self) -> None:
        gate = threading.Event()
        model = ThreadedModel([0.9, 0.1], gate)
        r = self.make(model, 0.01)
        with patch.object(sb_recalld, 'RERANK_BUDGET', 0.05):
            self.assertIsNone(r.order('q', [1, 2], ['a', 'b']))
            self.assertIsNone(r.order('q', [1, 2], ['a', 'b']))  # 앞 예측이 아직 도는 동안은 건너뛴다
        gate.set()
        r.worker.submit(lambda: None).result(5)                   # 앞 예측이 끝날 때까지
        self.assertTrue(r.busy.acquire(timeout=1))
        r.busy.release()
        self.assertEqual(len(model.threads), 1)


class LeanLoadTests(unittest.TestCase):
    """OpenVINO 변환본이 온전하고 그래픽 장치가 있으면 torch 없이 싣는다. 그 밖은 모두 예전 길이고, 실패한 이유를 남긴다.
    torch·transformers·openvino 가 없는 PC 에서도 돈다(가짜 모듈)."""

    FILES = ('model.xml', 'model.bin')

    def setUp(self) -> None:
        import types
        import numpy  # noqa: F401 — sys.platform 을 바꾸기 전에 읽어 둔다
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.snapshot = Path(tmp.name) / 'hub' / 'abcdef0123456789'
        self.snapshot.mkdir(parents=True)
        (self.snapshot / 'config.json').write_text('{"pad_token_id": 7}', encoding='utf-8')
        (self.snapshot / 'tokenizer_config.json').write_text('{"pad_token": "<pad>"}', encoding='utf-8')
        self.out = Path(tmp.name) / 'home' / 'models' / 'nlpai-lab--KURE-Reranker-nano' / 'openvino-abcdef012345'
        self.out.mkdir(parents=True)
        for name in self.FILES:
            (self.out / name).write_bytes(b'x')
        self.calls = calls = []   # 무엇을 어떤 순서로 실었나

        class Tokenizer:
            truncation, padding = {'direction': 'left'}, {'direction': 'left'}

            @staticmethod
            def from_file(path):
                calls.append('tokenizer')
                return Tokenizer()

            def token_to_id(self, token):
                return {'<pad>': 7}.get(token)

            def enable_truncation(self, max_length, **kw):
                self.cut = dict(kw, max_length=max_length)

            def enable_padding(self, **kw):
                self.fill = kw

            def encode_batch(self, pairs):
                ids = [[len(q), len(t)] + [self.fill['pad_id']] * 2 for q, t in pairs]
                return [types.SimpleNamespace(ids=row, attention_mask=[1, 1, 0, 0]) for row in ids]

        class Graph:
            inputs = [types.SimpleNamespace(get_any_name=lambda n=n: n) for n in ('input_ids', 'attention_mask')]

            def reshape(self, shapes):
                calls.append(('reshape', shapes))

        class Core:
            available_devices = ['CPU', 'GPU']

            def read_model(self, path):
                calls.append(('read', path))
                return Graph()

            def compile_model(self, model, device, props):
                assert sb_recalld.Reranker.predict_lock.locked()   # 생성부터 측정까지 한 잠금 안에서
                calls.append(('compile', device, props))
                return lambda x: [x[0][:, 0] * 1.0 + x[1].sum(1)]

        class Encoder:   # 예전 길의 torch CPU 재순위기
            def __init__(self, *a, **kw):
                calls.append('torch-cpu')

            def predict(self, pairs, batch_size=16):
                return [0.0] * len(pairs)
        mps = types.SimpleNamespace(is_available=lambda: False)
        self.torch = {'torch': types.SimpleNamespace(backends=types.SimpleNamespace(mps=mps), set_num_threads=lambda n: None),
                      'sentence_transformers': types.SimpleNamespace(CrossEncoder=Encoder)}
        self.modules = {'openvino': types.SimpleNamespace(Core=Core), 'tokenizers': types.SimpleNamespace(Tokenizer=Tokenizer),
                        'huggingface_hub': types.SimpleNamespace(
                            try_to_load_from_cache=lambda repo, name: str(self.snapshot / name)),
                        'torch': None, 'sentence_transformers': None, 'transformers': None}   # None = import 하면 ImportError
        for p in (patch.dict(sys.modules, self.modules), patch.dict(os.environ, {'SB_HOME': str(Path(tmp.name) / 'home')}),
                  patch.object(sys, 'platform', 'linux' if sys.platform == 'darwin' else sys.platform),
                  patch.object(sb_recalld, 'RERANK_DEVICE', 'auto'),
                  patch.object(sb_recalld, 'RERANK_MAXLEN', 0),
                  patch.object(sb_recalld, 'RERANK_MODEL', 'nlpai-lab/KURE-Reranker-nano')):
            p.start()
            self.addCleanup(p.stop)

    def load(self):
        import io
        r = sb_recalld.Reranker.__new__(sb_recalld.Reranker)
        r.model = r.error = r.backend = r.pair_s = None
        with patch.object(sys, 'stderr', io.StringIO()) as err:
            r._load()
        return r, [line for line in err.getvalue().splitlines() if line]

    def with_torch(self):
        """예전 길로 갔는지 보려고 torch 가 있는 척한다. OpenVINO 재순위기는 lean 인지만 적는다."""
        calls = self.calls

        class OpenVino:
            fail = ()

            def __init__(self, device, max_length, lean=False):
                calls.append('lean' if lean else 'openvino')
                self.lean = lean
                if lean and 'init' in OpenVino.fail:
                    raise RuntimeError('Exception from core.cpp:\ncompile failed\n')   # OpenVINO 오류는 여러 줄이다

            def predict(self, pairs, batch_size=16):
                if self.lean and 'predict' in OpenVino.fail:
                    raise RuntimeError('device lost')
                return [0.0] * len(pairs)
        for p in (patch.dict(sys.modules, self.torch), patch.object(sb_recalld, '_OpenVinoReranker', OpenVino)):
            p.start()
            self.addCleanup(p.stop)
        return OpenVino

    def test_complete_conversion_loads_without_torch(self) -> None:
        import numpy as np
        r, err = self.load()
        self.assertEqual((r.error, r.backend, err), (None, 'openvino-GPU', []))
        self.assertGreater(r.pair_s, 0)
        self.assertGreater(r.measured, 0)
        cache = str(self.out.parent / 'openvino-cache')
        self.assertEqual(self.calls, [
            'tokenizer', ('read', str(self.out / 'model.xml')),
            ('reshape', {'input_ids': [-1, 256], 'attention_mask': [-1, 256]}),
            ('compile', 'GPU', {'PERFORMANCE_HINT': 'LATENCY', 'CACHE_DIR': cache})])   # 컴파일 캐시를 예전 길과 함께 쓴다
        ids, mask = r.model._encode([('질의', '문서 하나'), ('질의', '')])
        self.assertEqual((ids.tolist(), ids.dtype, mask.dtype), ([[2, 5, 7, 7], [2, 0, 7, 7]], np.int64, np.int64))
        self.assertEqual(list(r.model.predict([('질의', '문서 하나')])), [4.0])

    def test_openvino_scores_in_small_batches_in_order(self) -> None:
        import numpy as np
        r, _ = self.load()
        sizes, buffer = [], np.zeros(64)

        def compiled(x):   # OpenVINO 처럼 출력 자리를 다시 쓴다 — 베껴 두지 않으면 앞 조각 점수가 덮인다
            sizes.append((len(x[0]), len(x[1])))
            buffer[:len(x[0])] = x[0][:, 1]
            return [buffer[:len(x[0])]]
        r.model.compiled = compiled
        scores = r.model.predict([('질의', '가' * n) for n in range(23)])
        self.assertEqual(sizes, [(10, 10), (10, 10), (3, 3)])
        self.assertEqual(scores.tolist(), [float(n) for n in range(23)])

    def test_model_is_hidden_until_measured(self) -> None:
        seen, original = [], sb_recalld._OpenVinoReranker.predict
        r = sb_recalld.Reranker.__new__(sb_recalld.Reranker)
        r.model = r.error = r.backend = r.pair_s = None
        with patch.object(sb_recalld._OpenVinoReranker, 'predict',
                          lambda m, pairs, batch_size=16: (seen.append(r.model), original(m, pairs))[1]):
            r._load()
        self.assertEqual(seen, [None, None])
        self.assertIsNotNone(r.model)

    def test_slow_probe_during_startup_is_measured_again(self) -> None:
        # 기동 중 다른 일에 밀려 느리게 잰 값으로 재순위가 줄거나 10분간 꺼지면 안 된다. (시작, 끝) 시각을 정해 준다.
        for clock, pair_s, retry_now in (((0, .08), .04, False),                            # 평소에는 한 번만 잰다
                                         ((0, 2, 5, 5.5, 6, 6.08), .04, False),            # 느리면 다시 재어 가장 빠른 값
                                         ((0, 2, 3, 6, 7, 9, 10, 12, 13, 15), 1.0, True)):  # 끝내 느리면 다음 요청 때 바로 다시
            with self.subTest(clock=clock), patch.object(sb_recalld.time, 'perf_counter', side_effect=clock):
                r, err = self.load()
                self.assertAlmostEqual(r.pair_s, pair_s)
                self.assertEqual((r.backend, err, r.measured == 0.0), ('openvino-GPU', [], retry_now))

    def test_incomplete_conversion_goes_the_old_way(self) -> None:
        self.with_torch()
        for name in self.FILES:
            for broken in ('missing', 'empty'):
                with self.subTest(file=name, broken=broken):
                    self.calls.clear()
                    (self.out / name).unlink()
                    if broken == 'empty':
                        (self.out / name).write_bytes(b'')
                    r, _ = self.load()
                    self.assertEqual((self.calls, r.backend, r.error), (['openvino'], 'openvino-GPU', None))
                    (self.out / name).write_bytes(b'x')

    def test_other_setups_go_the_old_way_silently(self) -> None:
        self.with_torch()
        cases = {'mac': (patch.object(sys, 'platform', 'darwin'), 'openvino'),
                 'torch by setting': (patch.object(sb_recalld, 'RERANK_DEVICE', 'torch'), 'torch-cpu'),
                 'no gpu': (patch.object(self.modules['openvino'].Core, 'available_devices', ['CPU']), 'torch-cpu'),
                 'model not checked': (patch.object(sb_recalld, 'RERANK_MODEL', 'demo/other-reranker'), 'openvino'),
                 'no model cache': (patch.object(self.modules['huggingface_hub'], 'try_to_load_from_cache',
                                                 lambda repo, name: None), 'openvino')}
        for name, (change, expected) in cases.items():
            with self.subTest(name), change:
                self.calls.clear()
                r, err = self.load()
                self.assertEqual((self.calls, err), ([expected], []))
                self.assertIsNotNone(r.model)

    def test_failure_falls_back_and_says_why(self) -> None:
        model = self.with_torch()
        for where, why in (('init', 'compile failed'), ('predict', 'device lost')):
            with self.subTest(where):
                self.calls.clear()
                model.fail = (where,)
                r, err = self.load()
                self.assertEqual(self.calls, ['lean', 'openvino'])     # 재순위가 조용히 꺼지지 않는다
                self.assertEqual((r.backend, r.error, r.model.lean), ('openvino-GPU', None, False))
                self.assertEqual(len(err), 1)
                self.assertIn(why, err[0])
                self.assertFalse(sb_recalld.Reranker.predict_lock.locked())

    def test_missing_package_falls_back_and_says_why(self) -> None:
        real, fake = sb_recalld._OpenVinoReranker, self.with_torch()
        for package in ('tokenizers', 'huggingface_hub'):
            with self.subTest(package), patch.dict(sys.modules, {package: None}):
                self.calls.clear()
                with patch.object(sb_recalld, '_OpenVinoReranker', lambda device, n, lean=False: (real if lean else fake)(device, n, lean)):
                    r, err = self.load()
                self.assertEqual((self.calls[-1], r.backend, len(err)), ('openvino', 'openvino-GPU', 1))
                self.assertIn(package, err[0])

    def test_padding_and_truncation_come_from_the_model_files(self) -> None:
        def write(name, **conf):
            (self.snapshot / name).write_text(json.dumps(conf), encoding='utf-8')
        tok = sb_recalld._file_tokenizer(self.snapshot, 64)
        self.assertEqual(tok.fill, {'length': 64, 'pad_id': 7, 'pad_token': '<pad>', 'direction': 'left'})   # tokenizer.json 의 방향
        self.assertEqual(tok.cut, {'max_length': 64, 'strategy': 'longest_first', 'direction': 'left'})
        write('tokenizer_config.json', pad_token={'content': '<pad>'}, padding_side='right', truncation_side='right')
        tok = sb_recalld._file_tokenizer(self.snapshot, 64)
        self.assertEqual((tok.fill['direction'], tok.cut['direction']), ('right', 'right'))   # tokenizer_config.json 이 우선
        write('config.json', pad_token_id=8)          # 서로 어긋나면 짐작하지 않는다
        self.assertRaises(ValueError, sb_recalld._file_tokenizer, self.snapshot, 64)
        write('config.json', pad_token_id=7)
        write('tokenizer_config.json', pad_token='<none>')
        self.assertRaises(ValueError, sb_recalld._file_tokenizer, self.snapshot, 64)
        write('tokenizer_config.json')
        self.assertRaises(KeyError, sb_recalld._file_tokenizer, self.snapshot, 64)


class TextsTests(unittest.TestCase):
    def test_texts_includes_facts_and_bounds_json_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / 'mem.db'
            con = sqlite3.connect(db_path)
            con.execute(
                'CREATE TABLE observations ('
                'id INTEGER PRIMARY KEY, title TEXT, subtitle TEXT, narrative TEXT, '
                'facts TEXT, concepts TEXT)'
            )
            con.executemany(
                'INSERT INTO observations VALUES (?, ?, ?, ?, ?, ?)',
                [
                    (1, 'title one', 'subtitle one', 'narrative one',
                     json.dumps(['fact alpha', 'fact beta']), json.dumps(['concept alpha'])),
                    (2, 'title two', None, 'narrative two', None, None),
                    (3, 'title three', 'subtitle three', None, '[]', '[]'),
                    (4, 'title four', 'subtitle four', 'narrative four', 'not-json',
                     json.dumps(['concept delta'])),
                    (5, 'title five', 'subtitle five', 'narrative five',
                     json.dumps(['z' * 5000]), json.dumps(['concept five'])),
                ],
            )
            con.commit()
            con.close()

            with patch.dict(os.environ, {'SB_CLAUDE_MEM_DB': str(db_path)}):
                with patch.object(sb_recalld, 'TEXT_VARIANT', 'C'):
                    texts = sb_recalld.Engine._texts([1, 2, 3, 4, 5])
                default_texts = sb_recalld.Engine._texts([1])

        self.assertIn('fact alpha', texts[1])
        self.assertIn('concept alpha', texts[1])
        self.assertEqual(set(texts), {1, 2, 3, 4, 5})
        self.assertLessEqual(max(map(len, texts.values())), 4000)
        self.assertEqual(sb_recalld.TEXT_VARIANT, 'C')
        self.assertIn('fact alpha', default_texts[1])


def vectors(col):
    v = sb_recalld.Vectors.__new__(sb_recalld.Vectors)
    v.lock = threading.Lock()
    v.col, v.client, v.stack, v.error = col, None, None, None
    v.building = threading.Lock()
    v.opened = 10 ** 12   # 갱신 스레드가 뜨지 않게
    v.next_retry = float('inf')
    return v


class VectorsTests(unittest.TestCase):
    def test_post_filters_doc_type_best_chunk_and_no_where(self) -> None:
        col = MagicMock()
        col.query.return_value = {
            'metadatas': [[{'sqlite_id': 1, 'doc_type': 'observation'}, {'sqlite_id': 1, 'doc_type': 'observation'},
                           {'sqlite_id': 9, 'doc_type': 'user_prompt'}, {'sqlite_id': 2, 'doc_type': 'observation'},
                           {'sqlite_id': True, 'doc_type': 'observation'}]],
            'distances': [[0.5, 0.2, 0.0, 0.4, 0.1]],
        }
        out = vectors(col).search('apple', 3)
        self.assertEqual([i for i, _ in out], [1, 2])
        self.assertAlmostEqual(out[0][1], 0.8)
        kwargs = col.query.call_args.kwargs
        self.assertNotIn('where', kwargs)            # doc_type 은 where 로 걸지 않는다(chroma #4089)
        self.assertEqual(kwargs['n_results'], 27)    # 관측 외 청크 몫만큼 9배

    def test_returns_none_while_closed_or_refreshing(self) -> None:
        self.assertIsNone(vectors(None).search('q', 3))
        v = vectors(MagicMock())
        v.lock.acquire()
        try:
            self.assertIsNone(v.search('q', 3))
        finally:
            v.lock.release()

    def test_query_error_is_recorded_not_raised(self) -> None:
        col = MagicMock()
        col.query.side_effect = RuntimeError('hnsw gone')
        v = vectors(col)
        self.assertIsNone(v.search('q', 3))
        self.assertIn('hnsw gone', v.error)


def engine(lexical_rows, vec, order=None, meta=None, texts=None):
    e = sb_recalld.Engine.__new__(sb_recalld.Engine)
    e.ko = MagicMock()
    e.lock = threading.Lock()
    e.last_sync = 10 ** 12
    e.df, e.n_docs = {}, 1
    e.vectors = MagicMock()
    e.vectors.search.return_value = vec
    e.reranker = MagicMock()
    e.reranker.order.return_value = order
    patches = [
        patch.object(sb_recalld.Engine, 'nouns', return_value=['계약', '단가', '거래처']),
        patch.object(sb_recalld.Engine, '_search', side_effect=lambda conn, match, project, n: lexical_rows),
        patch.object(sb_recalld.Engine, '_meta', return_value=meta or {}),
        patch.object(sb_recalld.Engine, '_texts', return_value=texts or {}),
        patch.object(sb_recalld, 'superseded_ids', return_value=set()),
        patch.object(sb_recalld, 'HYBRID', True),
    ]
    return e, patches


class EngineHybridTests(unittest.TestCase):
    LEX = [(10, -9.0, 'work', '거래처 단가 계약 갱신'), (11, -5.0, 'work', '거래처 메모')]

    def run_recall(self, e, patches):
        for p in patches:
            p.start()
        try:
            return e.recall('거래처 단가 계약 어떻게 됐어', '', 5)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_match_keeps_only_the_rarest_tokens_and_gate_uses_all(self) -> None:
        e, patches = engine(self.LEX, None)
        e.df, e.n_docs = {'계약': 50, '단가': 5, '거래처': 9}, 100
        seen = []
        patches[1] = patch.object(sb_recalld.Engine, '_search',
                                  side_effect=lambda conn, match, project, n: seen.append(match) or self.LEX)
        with patch.object(sb_recalld, 'MATCH_TOKENS', 2):
            d = self.run_recall(e, patches)
        self.assertEqual(seen[-1], '"단가" OR "거래처"')   # df 낮은 2개, 질의 순서 유지
        self.assertEqual(d['tokens'], ['계약', '단가', '거래처'])   # 판정·반환은 전체 단어
        self.assertEqual(d['gate']['matched'], 3)

    def test_match_unchanged_when_tokens_fit_the_cap(self) -> None:
        e, patches = engine(self.LEX, None)
        seen = []
        patches[1] = patch.object(sb_recalld.Engine, '_search',
                                  side_effect=lambda conn, match, project, n: seen.append(match) or self.LEX)
        self.run_recall(e, patches)
        self.assertEqual(seen[-1], '"계약" OR "단가" OR "거래처"')

    def test_each_recall_logs_stage_timings_without_query_text(self) -> None:
        import io
        e, patches = engine(self.LEX, [(20, 0.9), (10, 0.5)], order=[20, 10, 11], texts={10: 'a', 11: 'b', 20: 'c'})
        err = io.StringIO()
        with patch.object(sys, 'stderr', err):
            self.run_recall(e, patches)
        line = err.getvalue()
        self.assertRegex(line, r'sb_recalld: recall chars=16 toks=3 tok=\d+ fts=\d+ embed=\d+ vec=\d+ texts=\d+ '
                               r'rerank=\d+ post=\d+ total=\d+ vectors=on reranked=1 start=\d+\.\d')
        self.assertNotIn('거래처', line)

    def test_shows_hybrid_order_but_gates_on_keyword_top(self) -> None:
        # 벡터만 찾은 20번이 재순위 1위로 보이지만, 주입 판정은 키워드 1위(10번 본문)로 한다.
        e, patches = engine(self.LEX, [(20, 0.9), (10, 0.5)], order=[20, 10, 11],
                            texts={10: 'a', 11: 'b', 20: 'c'})
        d = self.run_recall(e, patches)
        self.assertEqual([it['id'] for it in d['items']], [20, 10, 11])
        self.assertTrue(d['gate']['pass'])
        self.assertEqual(d['gate']['matched'], 3)
        e.reranker.order.assert_called_once()

    def test_reranker_gets_the_response_deadline(self) -> None:
        e, patches = engine(self.LEX, [(20, 0.9), (10, 0.5)], order=[20, 10, 11], texts={10: 'a', 11: 'b', 20: 'c'})
        before = time.perf_counter()
        self.run_recall(e, patches)
        deadline = e.reranker.order.call_args.args[3]
        self.assertGreaterEqual(deadline, before + sb_recalld.RESPONSE_DEADLINE)
        self.assertLessEqual(deadline, time.perf_counter() + sb_recalld.RESPONSE_DEADLINE)

    def test_falls_back_to_keyword_order_without_vectors(self) -> None:
        e, patches = engine(self.LEX, None)
        d = self.run_recall(e, patches)
        self.assertEqual([it['id'] for it in d['items']], [10, 11])
        e.reranker.order.assert_not_called()

    def test_reranker_failure_keeps_fused_order(self) -> None:
        e, patches = engine(self.LEX, [(20, 0.9), (10, 0.5)], texts={10: 'a', 11: 'b', 20: 'c'})
        e.reranker.order.side_effect = RuntimeError('mps oom')
        d = self.run_recall(e, patches)
        self.assertEqual([it['id'] for it in d['items']][0], 20)   # 결합 순위(벡터 1위가 키워드 몫 0.3을 이김)

    def test_fresh_live_items_dropped_from_display_and_gate(self) -> None:
        # 키워드 1위(10번)가 방금 생긴 실시간 관찰이면 보이지도 않고 판정에도 안 쓰인다 → 11번 본문으로 판정.
        meta = {10: {'live': True, 'epoch': 10 ** 14, 'title': 't10'}, 11: {'live': False, 'epoch': 0, 'title': 't11'}}
        e, patches = engine(self.LEX, [(10, 0.9)], order=[10, 11], meta=meta, texts={10: 'a', 11: 'b'})
        d = self.run_recall(e, patches)
        self.assertEqual([it['id'] for it in d['items']], [11])
        self.assertEqual(d['gate']['matched'], 1)    # '거래처 메모'에는 '거래처'만 있다
        self.assertFalse(d['gate']['pass'])


class SearchOnceTests(unittest.TestCase):
    """_search 는 한 연결에서 같은 match 를 한 번만 훑는다. 결과는 FTS 에 바로 물은 것과 같아야 한다."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {'SB_CLAUDE_MEM_DB': str(Path(temp.name) / 'source.sqlite'),
                                      'SB_KO_INDEX': str(Path(temp.name) / 'index.sqlite')})
        env.start()
        self.addCleanup(env.stop)
        import sb_fts_ko
        self.open = lambda create=False: closing(sb_fts_ko.open_index(create=create))
        self.engine = sb_recalld.Engine.__new__(sb_recalld.Engine)
        rng, words = random.Random(7), ['계약', '단가', '거래처', '배포', '색인', '회의', '메모']
        with self.open(create=True) as conn, conn:
            for i in range(1, 301):   # 열에 하나는 글이 똑같아 점수가 같은 행이 된다
                self.add(conn, i, rng.choice(['work', 'home', 'lab']),
                         '계약 단가' if i % 10 == 0 else ' '.join(rng.choices(words, k=rng.randint(2, 12))))

    @staticmethod
    def add(conn, i, project, body) -> None:
        conn.execute('INSERT INTO ko_docs VALUES (?, ?, ?, ?, ?)', (i, project, '', '', 0))
        conn.execute('INSERT INTO ko_fts(rowid, obs_id, project, body) VALUES (?, ?, ?, ?)', (i, i, project, body))

    @staticmethod
    def direct(conn, match, project, limit):
        tags = [project] if isinstance(project, str) else project or []
        only = ' AND project IN (%s)' % ','.join('?' * len(tags)) if tags else ''
        return conn.execute('SELECT obs_id, bm25(ko_fts), project, body FROM ko_fts WHERE ko_fts MATCH ?' + only
                            + ' ORDER BY bm25(ko_fts), obs_id LIMIT ?', [match, *tags, limit]).fetchall()

    def test_same_rows_scores_and_order_as_a_direct_query(self) -> None:
        for match in ('"계약" OR "단가"', '"색인"', '"없는말"', '"계약" OR "거래처" OR "배포" OR "회의"'):
            for project in (None, 'work', ['work', 'lab'], ['nowhere']):
                for limit in (1, 7, 1000):
                    with self.subTest(match=match, project=project, limit=limit), self.open() as a, self.open() as b:
                        self.assertEqual(self.engine._search(a, match, project, limit), self.direct(b, match, project, limit))

    def test_second_search_neither_scans_again_nor_sees_newer_rows(self) -> None:
        with self.open() as conn:
            sql = []
            conn.set_trace_callback(sql.append)   # bm25 는 맞은 글마다 docsize 표를 읽는다 — 그 수가 곧 훑은 글 수다
            self.engine._search(conn, '"색인"', ['work'], 5)
            self.assertGreater(sum('docsize' in q for q in sql), 50)
            sql.clear()
            with self.open(create=True) as other, other:
                self.add(other, 999, 'work', '색인 ' * 40)
            again = [r[0] for r in self.engine._search(conn, '"색인"', None, 1000)]
            self.assertEqual(sum('docsize' in q for q in sql), 0)
            self.assertNotIn(999, again)   # 프로젝트용과 전체용이 같은 시점을 본다
        with self.open() as conn:          # 새 연결은 새로 훑는다
            self.assertIn(999, [r[0] for r in self.engine._search(conn, '"색인"', None, 1000)])


class IncrementalSyncTests(unittest.TestCase):
    """요청 경로의 동기화는 새 기록만 색인·df에 더한다(전체 검사는 기동 때와 FULL_SYNC_EVERY마다)."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = str(Path(temp.name) / 'source.sqlite')
        with sqlite3.connect(self.source) as db:
            db.execute('CREATE TABLE observations (id INTEGER PRIMARY KEY, project TEXT, title TEXT, subtitle TEXT, '
                       'narrative TEXT, text TEXT, facts TEXT, concepts TEXT, created_at_epoch INTEGER, content_hash TEXT)')
        env = patch.dict(os.environ, {'SB_CLAUDE_MEM_DB': self.source, 'SB_HOME': str(Path(temp.name) / 'home'),
                                      'SB_KO_INDEX': str(Path(temp.name) / 'index.sqlite')})
        env.start()
        self.addCleanup(env.stop)
        hybrid = patch.object(sb_recalld, 'HYBRID', False)
        hybrid.start()
        self.addCleanup(hybrid.stop)

    def insert(self, *rows) -> None:
        with sqlite3.connect(self.source) as db:
            db.executemany('INSERT INTO observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                           [(i, 'demo', '', '', '', text, '[]', '[]', 0, f'h{i}') for i, text in rows])

    def full_df(self, e):
        from collections import Counter
        df = Counter()
        with e.ko.open_index(create=False) as conn:
            for (body,) in conn.execute('SELECT body FROM ko_fts'):
                df.update(set((body or '').lower().split()))
        return df

    def test_regular_sync_appends_new_rows_without_a_full_scan(self) -> None:
        self.insert((1, '검색 색인을 개선했다'), (2, '배포 스크립트를 고쳤다'))
        e = sb_recalld.Engine()
        self.insert((3, '색인 동기화를 줄였다'), (4, '회수 지연을 재었다'))
        e.last_sync = 0.0
        with patch.object(e.ko, 'ensure_current', side_effect=AssertionError('full scan on the request path')):
            e._sync_now()
        self.assertEqual(dict(e.df), dict(self.full_df(e)))
        self.assertEqual(e.n_docs, 4)
        self.assertEqual(e.df_max_id, 4)

    def test_full_fallback_inside_append_new_recounts_df(self) -> None:
        self.insert((1, '검색 색인을 개선했다'))
        e = sb_recalld.Engine()
        e.last_sync = 0.0
        with patch.object(e.ko, 'append_new', return_value={'indexed': 1, 'full': True}), \
                patch.object(e, '_load_df') as recount, patch.object(e, '_add_new_df') as add:
            e._sync_now()
        recount.assert_called_once()
        add.assert_not_called()

    def test_sync_failure_is_logged_not_silent(self) -> None:
        self.insert((1, '검색 색인을 개선했다'))
        e = sb_recalld.Engine()
        e.last_sync = 0.0
        import io
        err = io.StringIO()
        with patch.object(e.ko, 'append_new', side_effect=RuntimeError('locked')), patch.object(sys, 'stderr', err):
            e._sync_now()
        self.assertIn('sync failed', err.getvalue())
        self.assertIn('locked', err.getvalue())

    def test_each_sync_logs_mode_rows_start_and_duration(self) -> None:
        self.insert((1, '검색 색인을 개선했다'))
        e = sb_recalld.Engine()
        self.insert((2, '회수 지연을 재었다'))
        e.last_sync = 0.0
        import io
        import re
        err = io.StringIO()
        with patch.object(sys, 'stderr', err):
            e._sync_now()
        self.assertRegex(err.getvalue(), re.compile(r'sb_recalld: sync mode=append rows=1 start=\d+\.\d took=\d+\.\d+s'))

    def test_failed_full_pass_waits_for_the_next_interval(self) -> None:
        self.insert((1, '검색 색인을 개선했다'))
        e = sb_recalld.Engine()
        e.last_sync = e.last_full = 0.0
        import io
        with patch.object(e.ko, 'ensure_current', side_effect=RuntimeError('busy')) as full, \
                patch.object(e.ko, 'append_new', return_value={'indexed': 0, 'full': False}) as append, \
                patch.object(sys, 'stderr', io.StringIO()):
            e._sync_now()
            e.last_sync = 0.0
            e._sync_now()
        full.assert_called_once()      # 실패해도 17초짜리 전체 검사를 매 주기 다시 하지 않는다
        append.assert_called_once()

    def test_full_pass_runs_once_the_full_sync_interval_passes(self) -> None:
        self.insert((1, '검색 색인을 개선했다'))
        e = sb_recalld.Engine()
        e.last_sync = e.last_full = 0.0
        with patch.object(e.ko, 'ensure_current', wraps=e.ko.ensure_current) as full:
            e._sync_now()
        full.assert_called_once_with(verify=True)   # 원장 지문이 같아도 모든 행을 대조한다

    def test_restart_serves_existing_index_while_full_pass_runs_behind(self) -> None:
        # 키트 갱신으로 Kiwi 판이 바뀐 PC: 기동 재구축이 끝날 때까지 회수가 매번 시간 초과였다(2026-12-05)
        self.insert((1, '거래처 단가 계약서 회신'))
        sb_recalld.Engine()   # 색인을 만든다
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        def slow_full_pass(*_a, **_k):
            started.set()
            release.wait(5)
            finished.set()
            return {}
        with patch('sb_fts_ko.ensure_current', side_effect=slow_full_pass):
            e = sb_recalld.Engine()   # 전체 검사를 기다리지 않고 돌아온다
            self.assertTrue(started.wait(2))
            self.assertFalse(finished.is_set())        # 전체 검사가 끝나기 전에 돌아왔다
            self.assertEqual(e.df_max_id, 1)            # 기존 색인으로 드문 단어를 판정한다
            self.assertGreater(e.df['거래처'], 0)
            with patch('threading.Thread') as extra:
                e.sync()                                # 요청 경로가 동기화를 하나 더 띄우지 않는다
            extra.assert_not_called()
            release.set()
        self.assertTrue(e.lock.acquire(timeout=5))     # 뒤 전체 검사가 끝난 뒤 정리
        e.lock.release()

    def test_missing_index_is_built_before_serving(self) -> None:
        self.insert((1, '거래처 단가 계약서 회신'))
        with patch('threading.Thread') as background:
            e = sb_recalld.Engine()
        background.assert_not_called()
        self.assertEqual(e.df_max_id, 1)


if __name__ == '__main__':
    unittest.main()


class IntentModeTests(unittest.TestCase):
    LEX = [(10, -9.0, 'work', '거래처 단가 계약 갱신'), (11, -5.0, 'work', '거래처 메모')]

    def run_mode(self, mode):
        e, patches = engine(self.LEX, [(10, 0.9)], order=[10, 11], texts={10: 'a', 11: 'b'})
        e.vectors.embed.return_value = [1.0, 0.0]
        e.intent = {'w': [-1.0, 0.0], 'b': 0.0, 'threshold': 0.0}   # 이 질의는 '일 질문 아님'(점수 -1)
        env = {'SB_RECALLD_INTENT_MODE': mode} if mode else {}
        patches.append(patch.dict(os.environ, env))
        for p in patches:
            p.start()
        try:
            if not mode:
                os.environ.pop('SB_RECALLD_INTENT_MODE', None)
            return e.recall('거래처 단가 계약 어떻게 됐어', '', 5)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_shadow_is_default_and_only_records(self) -> None:
        d = self.run_mode(None)
        self.assertTrue(d['gate']['pass'])
        self.assertTrue(d['gate']['intent_block'])
        self.assertLess(d['gate']['intent'], 0)

    def test_enforce_blocks(self) -> None:
        d = self.run_mode('enforce')
        self.assertFalse(d['gate']['pass'])
        self.assertTrue(d['gate']['intent_block'])


class FakeCol:
    def __init__(self, path):
        self.oid = 2 if path.endswith('chroma-recalld-b') else 1   # 어느 칸에서 열었는지 결과로 드러낸다

    def query(self, **kwargs):
        return {'metadatas': [[{'sqlite_id': self.oid, 'doc_type': 'observation'}]], 'distances': [[0.1]]}

    def get(self, **kwargs):
        return {'embeddings': [[0.0, 0.0]]}


class FakeClient:
    def __init__(self, path, settings=None):
        self.path, self.closed = path, False

    def get_collection(self, name):
        return FakeCol(self.path)

    def close(self):
        self.closed = True


class VectorRefreshTests(unittest.TestCase):
    """2026-11-30: 스냅샷(약 14GB·50초)을 30분마다 새로 뜨며 실패하면 벡터가 꺼지던 문제.
    하루 1회 조용한 시간에 비어 있는 칸에 새로 뜨고, 다 열린 뒤에만 바꿔 끼운다."""

    def setUp(self) -> None:
        import contextlib
        import types
        import sb_search
        self.sb_search = sb_search
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / 'source-chroma'
        env = patch.dict(os.environ, {'SB_HOME': str(Path(temp.name) / 'home'), 'SB_CHROMA_PATH': str(self.source)})
        env.start()
        self.addCleanup(env.stop)
        chromadb = types.ModuleType('chromadb')
        chromadb.PersistentClient = FakeClient
        config = types.ModuleType('chromadb.config')
        config.Settings = lambda **kwargs: kwargs
        embedding = types.ModuleType('sb_embedding')
        embedding.register = lambda: None
        modules = patch.dict(sys.modules, {'chromadb': chromadb, 'chromadb.config': config, 'sb_embedding': embedding})
        modules.start()
        self.addCleanup(modules.stop)
        self.copies = []
        self.fail_copy = False
        self.during = None

        def snapshot(path, snapshot_path=None, ttl=None):
            self.copies.append((Path(snapshot_path), ttl))

            @contextlib.contextmanager
            def copy():
                if self.during:
                    self.during()
                if self.fail_copy:
                    raise sqlite3.OperationalError('database is locked')
                yield str(snapshot_path)
            return copy()
        fake = patch.object(sb_search, '_vector_snapshot', side_effect=snapshot)
        fake.start()
        self.addCleanup(fake.stop)
        self.slot_a, self.slot_b = sb_recalld.Vectors.slots()

    def make(self):
        with patch.object(sb_recalld.Vectors, 'refresh'):   # 생성자의 첫 적재 스레드는 막고 직접 부른다
            return sb_recalld.Vectors()

    def complete_slot(self, slot, created):
        import contextlib
        slot.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(slot / 'chroma.sqlite3')) as conn:
            conn.execute('CREATE TABLE segments (id TEXT, scope TEXT)')
            conn.commit()
        meta = dict(created_at_epoch=created, source_path=str(self.source), source_generation='g',
                    source_mtime=0, bytes=1, files=self.sb_search._file_manifest(slot))
        (slot / 'snapshot_meta.json').write_text(json.dumps(meta), encoding='utf-8')

    def test_failed_refresh_keeps_old_collection_and_vectors_on(self) -> None:
        v = self.make()
        v.refresh()
        old_col, old_client = v.col, v.client
        self.fail_copy = True
        v.refresh()
        self.assertIs(v.col, old_col)
        self.assertFalse(old_client.closed)
        self.assertEqual(v.search('q', 3), [(1, 0.9)])
        self.assertIn('locked', v.error)
        h = v.health()
        self.assertTrue(h['vectors'])
        self.assertIsNotNone(h['vectors_age_s'])
        self.assertAlmostEqual(h['vectors_next_retry_s'], 120, delta=5)

    def test_successful_refresh_swaps_slot_and_closes_old_client(self) -> None:
        v = self.make()
        v.refresh()
        first = v.client
        v.refresh()
        self.assertEqual([slot for slot, _ in self.copies], [self.slot_a, self.slot_b])
        self.assertEqual({ttl for _, ttl in self.copies}, {0})
        self.assertTrue(first.closed)
        self.assertFalse(v.client.closed)
        self.assertEqual(v.slot, self.slot_b)
        self.assertEqual(v.search('q', 3), [(2, 0.9)])
        v.refresh()
        self.assertEqual(self.copies[-1][0], self.slot_a)   # 다음엔 다시 쉬고 있는 칸으로

    def test_search_during_build_uses_old_collection(self) -> None:
        v = self.make()
        v.refresh()
        seen = {}

        def during():
            seen['locked'] = v.lock.locked()
            seen['hits'] = v.search('q', 3)
        self.during = during
        v.refresh()
        self.assertFalse(seen['locked'])
        self.assertEqual(seen['hits'], [(1, 0.9)])
        self.assertEqual(v.search('q', 3), [(2, 0.9)])

    def test_backoff_doubles_to_cap_and_resets(self) -> None:
        v = self.make()
        self.fail_copy = True
        seen = []
        for _ in range(6):
            v.refresh()
            seen.append(v.backoff)
        self.assertEqual(seen, [120, 240, 480, 960, 1800, 1800])
        self.assertIsNone(v.col)
        self.assertFalse(v.due(v.next_retry - 1))
        with patch.object(sb_recalld, '_local_hour', return_value=12):
            self.assertTrue(v.due(v.next_retry + 1))   # 벡터가 없으면 시간대와 상관없이 다시 시도
        self.fail_copy = False
        v.refresh()
        self.assertIsNotNone(v.col)
        self.assertEqual((v.backoff, v.next_retry, v.error), (0.0, 0.0, None))
        self.assertIsNone(v.health()['vectors_next_retry_s'])

    def test_refresh_only_when_old_and_inside_quiet_window(self) -> None:
        self.assertEqual([h for h in range(24) if sb_recalld._quiet_hour(h, (3, 6))], [3, 4, 5])
        self.assertEqual([h for h in range(24) if sb_recalld._quiet_hour(h, (23, 2))], [0, 1, 23])
        v = self.make()
        v.refresh()
        now = v.opened + sb_recalld.VEC_REFRESH + 1
        with patch.object(sb_recalld, '_local_hour', return_value=4):
            self.assertTrue(v.due(now))
            self.assertFalse(v.due(v.opened + 60))      # 하루가 안 된 스냅샷은 그대로 쓴다
        with patch.object(sb_recalld, '_local_hour', return_value=7):
            self.assertFalse(v.due(now))
        self.fail_copy = True
        v.refresh()
        self.assertIsNotNone(v.col)
        retry = v.next_retry + sb_recalld.VEC_REFRESH + 1   # 실패 뒤 대기를 넘긴 시점
        with patch.object(sb_recalld, '_local_hour', return_value=4):
            self.assertFalse(v.due(v.next_retry - 1))
            self.assertTrue(v.due(retry))
        with patch.object(sb_recalld, '_local_hour', return_value=12):
            self.assertFalse(v.due(retry))

    def test_startup_reuses_fresh_complete_slot_without_copy(self) -> None:
        now = time.time()
        self.complete_slot(self.slot_a, now - 7200)
        self.complete_slot(self.slot_b, now - 60)
        v = self.make()
        v.refresh()
        self.assertEqual(self.copies, [])
        self.assertEqual(v.slot, self.slot_b)
        self.assertAlmostEqual(v.opened, now - 60, delta=1)
        self.assertEqual(v.search('q', 3), [(2, 0.9)])
        v.refresh()
        self.assertEqual(self.copies[0][0], self.slot_a)   # 갱신은 쉬고 있는 칸으로

    def test_startup_copies_when_slots_are_stale(self) -> None:
        self.complete_slot(self.slot_b, time.time() - sb_recalld.VEC_REFRESH - 60)
        v = self.make()
        v.refresh()
        self.assertEqual([slot for slot, _ in self.copies], [self.slot_a])
        self.assertEqual(v.slot, self.slot_a)
