"""backend/ai/models/spire/spire_vec_server.py — 2-Slab 零拷贝 SharedMemory GPU 批量推理 + 协作式 VecEnv

针对 Windows WDDM 与 Python 并发深度优化：
  1. 2-Slab 连续共享内存布局：把全部 16 个状态键 + mask 打包为 1 块 `int32(119)` Slab
     与 1 块 `float32(882)` Slab。主进程每批仅做 **2 次锁页（pinned）H2D 拷贝**（原 17 次
     未锁页花式索引），在 GPU 上零拷贝 `.view()` 还原字典并走 `inference_mode`。
  2. 无 15ms 定时器抖动的动态合批：服务端知晓当前活跃 worker 数（`set_expected_workers`），
     收到首个请求后通过 `get_nowait()` 在短窗口内合并多个 worker，一旦齐活或满批立即发射。
  3. Worker 内协作式 Lockstep VecEnv：任意时刻仅 1 局持有 `_exec_lock` 并严格保存/恢复
     独立 `random` 状态，确保 0 数据竞争、0 死锁、与串行逐局 100% 确定性一致。
"""

from __future__ import annotations

import copy
import queue
import random
import threading
import time
from contextlib import suppress
from multiprocessing import shared_memory
from typing import TYPE_CHECKING, Any

import numpy as np

from backend.ai.models.spire.spire_encoder import (
    BENCH_CONSEQ_DIM,
    GLOBAL_FEAT_DIM,
    OPP_SKILL_FEAT_DIM,
    OWN_SKILL_FEAT_DIM,
    SPRITE_BASE_STATES_DIM,
    SPRITE_STATS_DIM,
)
from backend.ai.search.mcts_actions import NUM_ACTIONS
from backend.common.constants import ITEM_VARIANT_SLOTS

if TYPE_CHECKING:
    import torch

    from backend.ai.models.spire.spire_model import SpireBattleNet

# ═══════════════════════════════════════════════════════════════════
# 2-Slab 共享内存布局（int32 slab: 119 元素 + float32 slab: 882 元素）
# ═══════════════════════════════════════════════════════════════════

_INT_SPECS: tuple[tuple[str, tuple[int, ...]], ...] = (
    ("sprite_ids", (12,)),
    ("trait_ids", (12,)),
    ("sprite_elements", (12, 2)),
    ("skill_ids", (10,)),
    ("skill_elements", (10, 2)),
    ("opp_skill_ids", (10,)),
    ("opp_skill_elements", (10, 2)),
    ("form_elements", (ITEM_VARIANT_SLOTS, 2)),
    ("global_elements", (1,)),
)

_FLT_SPECS: tuple[tuple[str, tuple[int, ...]], ...] = (
    ("sprite_stats", (12, SPRITE_STATS_DIM)),
    ("sprite_states", (12, SPRITE_BASE_STATES_DIM)),
    ("skill_features", (10, OWN_SKILL_FEAT_DIM)),
    ("opp_skill_features", (10, OPP_SKILL_FEAT_DIM)),
    ("bench_conseq", (5, BENCH_CONSEQ_DIM)),
    ("form_avail", (ITEM_VARIANT_SLOTS,)),
    ("global_features", (GLOBAL_FEAT_DIM,)),
    ("_mask", (NUM_ACTIONS,)),
)


def _slab_slices(specs: tuple[tuple[str, tuple[int, ...]], ...]) -> tuple[int, tuple[tuple[str, tuple[int, ...], int, int], ...]]:
    offset = 0
    out: list[tuple[str, tuple[int, ...], int, int]] = []
    for name, shape in specs:
        size = int(np.prod(shape))
        out.append((name, shape, offset, offset + size))
        offset += size
    return offset, tuple(out)


INT_SLAB_DIM, _INT_SLICES = _slab_slices(_INT_SPECS)
FLT_SLAB_DIM, _FLT_SLICES = _slab_slices(_FLT_SPECS)


def _align8(n: int) -> int:
    return (n + 7) & ~7


def compute_shm_layout(num_workers: int, envs_per_worker: int) -> tuple[int, dict[str, tuple[int, tuple[int, ...], Any]]]:
    """计算 2-Slab 请求块与输出块在 SharedMemory 内的偏移布局。"""
    specs: tuple[tuple[str, tuple[int, ...], Any], ...] = (
        ("req_int", (num_workers, envs_per_worker, INT_SLAB_DIM), np.int32),
        ("req_flt", (num_workers, envs_per_worker, FLT_SLAB_DIM), np.float32),
        ("out_value", (num_workers, envs_per_worker), np.float32),
        ("out_probs", (num_workers, envs_per_worker, NUM_ACTIONS), np.float32),
    )
    offset = 0
    layout: dict[str, tuple[int, tuple[int, ...], Any]] = {}
    for name, shape, dtype in specs:
        nbytes = int(np.prod(shape)) * np.dtype(dtype).itemsize
        layout[name] = (offset, shape, dtype)
        offset = _align8(offset + nbytes)
    return offset, layout


class SpireSharedBuffer:
    """对同一块 SharedMemory 的 2-Slab NumPy 视图（主进程 create=True，worker create=False）。"""

    def __init__(
        self,
        num_workers: int,
        envs_per_worker: int,
        *,
        name: str | None = None,
        create: bool = False,
    ):
        self.num_workers = int(num_workers)
        self.envs_per_worker = int(envs_per_worker)
        total_bytes, layout = compute_shm_layout(self.num_workers, self.envs_per_worker)
        if create:
            self.shm = shared_memory.SharedMemory(create=True, size=total_bytes)
        else:
            if not name:
                raise ValueError("SharedMemory name is required when create=False")
            self.shm = shared_memory.SharedMemory(name=name, create=False)
        self.name: str = self.shm.name
        buf = self.shm.buf
        self.req_int = np.ndarray(layout["req_int"][1], dtype=np.int32, buffer=buf, offset=layout["req_int"][0])
        self.req_flt = np.ndarray(layout["req_flt"][1], dtype=np.float32, buffer=buf, offset=layout["req_flt"][0])
        self.out_value = np.ndarray(layout["out_value"][1], dtype=np.float32, buffer=buf, offset=layout["out_value"][0])
        self.out_probs = np.ndarray(layout["out_probs"][1], dtype=np.float32, buffer=buf, offset=layout["out_probs"][0])

    def write_request(self, worker_id: int, slot: int, state: dict[str, np.ndarray], mask: np.ndarray) -> None:
        dst_i = self.req_int[worker_id, slot]
        for key, _shape, lo, hi in _INT_SLICES:
            dst_i[lo:hi] = state[key].reshape(-1)
        dst_f = self.req_flt[worker_id, slot]
        for key, _shape, lo, hi in _FLT_SLICES:
            dst_f[lo:hi] = mask if key == "_mask" else state[key].reshape(-1)

    def read_response(self, worker_id: int, slot: int) -> tuple[float, np.ndarray]:
        val = float(self.out_value[worker_id, slot])
        probs = np.array(self.out_probs[worker_id, slot], dtype=np.float32, copy=True)
        return val, probs

    def close(self, *, unlink: bool = False) -> None:
        self.req_int = None  # type: ignore[assignment]
        self.req_flt = None  # type: ignore[assignment]
        self.out_value = None  # type: ignore[assignment]
        self.out_probs = None  # type: ignore[assignment]
        with suppress(Exception):
            self.shm.close()
        if unlink:
            with suppress(Exception):
                self.shm.unlink()


def _unpack_slabs_on_device(
    gpu_int: torch.Tensor, gpu_flt: torch.Tensor, batch_size: int
) -> tuple[dict[str, torch.Tensor], torch.Tensor]:
    """在目标设备上零拷贝切分 2 个连续 Slab → (state_dict, mask)。"""
    state: dict[str, torch.Tensor] = {}
    for key, shape, lo, hi in _INT_SLICES:
        state[key] = gpu_int[:, lo:hi].view(batch_size, *shape)
    mask: torch.Tensor | None = None
    for key, shape, lo, hi in _FLT_SLICES:
        view = gpu_flt[:, lo:hi].view(batch_size, *shape)
        if key == "_mask":
            mask = view
        else:
            state[key] = view
    assert mask is not None
    return state, mask


# ═══════════════════════════════════════════════════════════════════
# 主进程 GPU 批量推理服务器
# ═══════════════════════════════════════════════════════════════════

_STOP_SENTINEL = None
_GRAPH_BUCKETS: tuple[int, ...] = (16, 32, 64, 128, 256)


class _CUDAGraphBucket:
    """单个固定批大小的 CUDA Graph 捕获条目（消除 Windows WDDM ~7ms 内核发射开销）。"""

    __slots__ = ("bucket_size", "graph", "static_int", "static_flt", "static_out")

    def __init__(self, model: SpireBattleNet, bucket_size: int, device: str):
        import torch

        self.bucket_size = bucket_size
        self.static_int = torch.zeros((bucket_size, INT_SLAB_DIM), dtype=torch.int32, device=device)
        self.static_flt = torch.zeros((bucket_size, FLT_SLAB_DIM), dtype=torch.float32, device=device)
        # 填充尾部 mask=1.0，保证非活跃 padding 行永不触发全 -inf softmax NaN
        self.static_flt[:, -NUM_ACTIONS:].fill_(1.0)

        warmup_stream = torch.cuda.Stream(device=device)
        warmup_stream.wait_stream(torch.cuda.current_stream(device=device))
        with torch.cuda.stream(warmup_stream), torch.inference_mode():
            for _ in range(3):
                x, m = _unpack_slabs_on_device(self.static_int, self.static_flt, bucket_size)
                v, p = model.forward_with_mask(x, m)
                _ = torch.cat((v.float(), p.float()), dim=-1)
        torch.cuda.current_stream(device=device).wait_stream(warmup_stream)

        self.graph = torch.cuda.CUDAGraph()
        with torch.cuda.graph(self.graph), torch.inference_mode():
            x, m = _unpack_slabs_on_device(self.static_int, self.static_flt, bucket_size)
            v, p = model.forward_with_mask(x, m)
            self.static_out = torch.cat((v.float(), p.float()), dim=-1)


class SpireGPUInferenceServer:
    """主进程后台线程：2-Slab 锁页 H2D + CUDA Graph 静态图重放 + 动态多 worker 合批推理。"""

    def __init__(
        self,
        num_workers: int,
        envs_per_worker: int,
        device: str,
        *,
        ctx,
        max_batch_size: int = 512,
        wait_ms: float = 1.0,
        reply_timeout_s: float = 300.0,
        use_bf16: bool = False,
        use_cuda_graph: bool = True,
    ):
        import torch

        self.num_workers = int(num_workers)
        self.envs_per_worker = int(envs_per_worker)
        self.device = device
        self.max_batch_size = max(1, int(max_batch_size))
        self.wait_s = max(0.0, float(wait_ms) / 1000.0)
        self.reply_timeout_s = max(0.5, float(reply_timeout_s))
        self._is_cuda = self.device.startswith("cuda")
        self._use_amp = bool(use_bf16 and self._is_cuda and torch.cuda.is_bf16_supported())
        self._use_cuda_graph = bool(use_cuda_graph and self._is_cuda and not self._use_amp)
        self._expected_workers = self.num_workers

        self.shm_buf = SpireSharedBuffer(self.num_workers, self.envs_per_worker, create=True)
        self.request_queue = ctx.Queue()
        self._worker_reply_recv: list[Any] = []
        self._server_reply_send: list[Any] = []
        for _ in range(self.num_workers):
            r_conn, s_conn = ctx.Pipe(duplex=False)
            self._worker_reply_recv.append(r_conn)
            self._server_reply_send.append(s_conn)

        # 预分配锁页 Host 缓冲区（CUDA 下仅需 2 次异步 DMA 传输）
        cap = max(self.max_batch_size, self.num_workers * self.envs_per_worker)
        self._pin_int = torch.empty((cap, INT_SLAB_DIM), dtype=torch.int32, pin_memory=self._is_cuda)
        self._pin_flt = torch.empty((cap, FLT_SLAB_DIM), dtype=torch.float32, pin_memory=self._is_cuda)
        self._pin_int_np = self._pin_int.numpy()
        self._pin_flt_np = self._pin_flt.numpy()

        self._models_lock = threading.Lock()
        self._models: dict[str, SpireBattleNet] = {}
        self._graphs: dict[str, dict[int, _CUDAGraphBucket]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: BaseException | None = None

        self.total_batches = 0
        self.total_items = 0
        self.total_gpu_s = 0.0

    def set_expected_workers(self, count: int) -> None:
        self._expected_workers = max(1, min(self.num_workers, int(count)))

    def worker_connect_info(self, worker_id: int) -> dict[str, Any]:
        return {
            "worker_id": worker_id,
            "shm_name": self.shm_buf.name,
            "num_workers": self.num_workers,
            "envs_per_worker": self.envs_per_worker,
            "request_queue": self.request_queue,
            "reply_conn": self._worker_reply_recv[worker_id],
            "reply_timeout_s": self.reply_timeout_s,
        }

    def register_model(self, model_id: str, model: SpireBattleNet) -> None:
        import torch

        with self._models_lock:
            existing = self._models.get(model_id)
            if existing is not None:
                # 就地拷入新权重（参数张量地址不变，已捕获的 CUDA Graph 自动生效）
                existing.load_state_dict(model.state_dict())
                existing.eval()
                if self._is_cuda:
                    torch.cuda.synchronize(self.device)
            else:
                clone = copy.deepcopy(model).to(self.device).eval()
                for p in clone.parameters():
                    p.requires_grad_(False)
                self._models[model_id] = clone
                self._graphs.pop(model_id, None)

    def register_checkpoint(self, model_id: str, path: str) -> None:
        from backend.ai.models.spire.spire_model import SpireBattleNet

        model = SpireBattleNet.load(path, device=self.device)
        with self._models_lock:
            for p in model.parameters():
                p.requires_grad_(False)
            self._models[model_id] = model.eval()
            self._graphs.pop(model_id, None)

    def unregister_model(self, model_id: str) -> None:
        import torch

        with self._models_lock:
            removed_model = self._models.pop(model_id, None)
            removed_graphs = self._graphs.pop(model_id, None)
            if self._is_cuda and (removed_model is not None or removed_graphs):
                del removed_model, removed_graphs
                torch.cuda.empty_cache()

    def _select_graph_bucket(self, n: int) -> int | None:
        if not self._use_cuda_graph:
            return None
        for b in _GRAPH_BUCKETS:
            if n <= b:
                return b
        return None

    def _forward_model(self, model_id: str, model: SpireBattleNet, n: int) -> tuple[np.ndarray, np.ndarray]:
        import torch

        bucket = self._select_graph_bucket(n)
        if bucket is not None:
            model_graphs = self._graphs.setdefault(model_id, {})
            entry = model_graphs.get(bucket)
            if entry is None:
                try:
                    entry = _CUDAGraphBucket(model, bucket, self.device)
                    model_graphs[bucket] = entry
                except RuntimeError:
                    # 环境不支持 CUDA Graph 时自动降级回 eager
                    self._use_cuda_graph = False
                    entry = None
            if entry is not None:
                entry.static_int[:n].copy_(self._pin_int[:n], non_blocking=True)
                entry.static_flt[:n].copy_(self._pin_flt[:n], non_blocking=True)
                entry.graph.replay()
                out_np = entry.static_out[:n].to("cpu").numpy()
                return out_np[:, 0], out_np[:, 1:]

        gi = self._pin_int[:n].to(self.device, non_blocking=self._is_cuda)
        gf = self._pin_flt[:n].to(self.device, non_blocking=self._is_cuda)
        x, m = _unpack_slabs_on_device(gi, gf, n)

        with (
            torch.inference_mode(),
            torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=self._use_amp),
        ):
            values_t, probs_t = model.forward_with_mask(x, m)

        out_np = torch.cat((values_t.float(), probs_t.float()), dim=-1).to("cpu").numpy()
        return out_np[:, 0], out_np[:, 1:]

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="SpireGPUServer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with suppress(Exception):
            self.request_queue.put(_STOP_SENTINEL, timeout=1.0)
        if self._thread is not None:
            self._thread.join(timeout=10.0)
            self._thread = None
        for conn in (*self._server_reply_send, *self._worker_reply_recv):
            with suppress(Exception):
                conn.close()
        with suppress(Exception):
            self.request_queue.close()
        self.shm_buf.close(unlink=True)

    def _collect_requests(self) -> list[tuple[int, dict[str, list[int]]]]:
        batch: list[tuple[int, dict[str, list[int]]]] = []
        total = 0
        while not self._stop.is_set():
            try:
                item = self.request_queue.get(timeout=0.05)
            except queue.Empty:
                continue
            if item is _STOP_SENTINEL:
                self._stop.set()
                return []
            batch.append(item)
            total += sum(len(slots) for slots in item[1].values())
            break

        target_workers = self._expected_workers
        if not batch or target_workers <= 1:
            return batch

        # 总是先非阻塞 drain 队列中已就绪的全部 worker；再在短窗口内合批，避开 Windows 15ms 定时器抖动
        deadline = time.perf_counter() + self.wait_s
        while total < self.max_batch_size and len(batch) < target_workers:
            try:
                item = self.request_queue.get_nowait()
            except queue.Empty:
                if self.wait_s <= 0.0 or time.perf_counter() >= deadline:
                    break
                time.sleep(0)
                continue
            if item is _STOP_SENTINEL:
                self._stop.set()
                break
            batch.append(item)
            total += sum(len(slots) for slots in item[1].values())
        return batch

    def _run(self) -> None:
        req_int = self.shm_buf.req_int
        req_flt = self.shm_buf.req_flt
        out_val = self.shm_buf.out_value
        out_prb = self.shm_buf.out_probs

        while not self._stop.is_set():
            requests = self._collect_requests()
            if not requests:
                continue

            by_model: dict[str, list[tuple[int, list[int]]]] = {}
            worker_ids: list[int] = []
            for wid, slots_by_model in requests:
                worker_ids.append(wid)
                for mid, slots in slots_by_model.items():
                    by_model.setdefault(mid, []).append((wid, slots))

            try:
                t0 = time.perf_counter()
                with self._models_lock:
                    for mid, groups in by_model.items():
                        model = self._models[mid]
                        n = sum(len(slots) for _, slots in groups)
                        # 把本批请求的 2 个 Slab 连续拷贝进预分配锁页缓冲区
                        pos = 0
                        for wid, slots in groups:
                            k = len(slots)
                            if slots == list(range(k)):
                                self._pin_int_np[pos : pos + k] = req_int[wid, :k]
                                self._pin_flt_np[pos : pos + k] = req_flt[wid, :k]
                            else:
                                self._pin_int_np[pos : pos + k] = req_int[wid, slots]
                                self._pin_flt_np[pos : pos + k] = req_flt[wid, slots]
                            pos += k

                        vals_np, probs_np = self._forward_model(mid, model, n)

                        pos = 0
                        for wid, slots in groups:
                            k = len(slots)
                            if slots == list(range(k)):
                                out_val[wid, :k] = vals_np[pos : pos + k]
                                out_prb[wid, :k] = probs_np[pos : pos + k]
                            else:
                                out_val[wid, slots] = vals_np[pos : pos + k]
                                out_prb[wid, slots] = probs_np[pos : pos + k]
                            pos += k

                        self.total_batches += 1
                        self.total_items += n

                self.total_gpu_s += time.perf_counter() - t0
                for wid in worker_ids:
                    self._server_reply_send[wid].send(True)
            except BaseException as exc:
                self.error = exc
                for wid in worker_ids:
                    with suppress(Exception):
                        self._server_reply_send[wid].send(False)
                # 关闭全部 worker 回复管道：确保未落入本批的其他 worker 下次 recv() 立刻 EOF 唤醒而非永久阻塞
                for conn in self._server_reply_send:
                    with suppress(Exception):
                        conn.close()
                self._stop.set()
                break


# ═══════════════════════════════════════════════════════════════════
# Worker 侧：协作式 Lockstep VecEnv 批次协调器
# ═══════════════════════════════════════════════════════════════════

class CooperativeVecBatcher:
    """单 worker 内的协作式多线程屏障：0 数据竞争、100% 确定性、0 死锁。"""

    def __init__(
        self,
        worker_id: int,
        shm_buf: SpireSharedBuffer,
        request_queue,
        reply_conn,
        active_count: int,
        *,
        reply_timeout_s: float = 300.0,
    ):
        self.worker_id = int(worker_id)
        self.shm_buf = shm_buf
        self.request_queue = request_queue
        self.reply_conn = reply_conn
        self._reply_timeout_s = max(0.5, float(reply_timeout_s))

        self._exec_lock = threading.Lock()
        self._cond = threading.Condition()
        self._active_count = int(active_count)
        self._waiting: dict[str, list[int]] = {}
        self._waiting_total = 0
        self._generation = 0
        self.error: BaseException | None = None

    def acquire_exec(self, saved_rng_state=None):
        self._exec_lock.acquire()
        if saved_rng_state is not None:
            random.setstate(saved_rng_state)

    def release_exec(self):
        rng_state = random.getstate()
        self._exec_lock.release()
        return rng_state

    def _flush_locked(self) -> None:
        if self._waiting_total <= 0:
            return
        payload = (self.worker_id, self._waiting)
        self._waiting = {}
        self._waiting_total = 0
        try:
            self.request_queue.put(payload, timeout=self._reply_timeout_s)
            if not self.reply_conn.poll(self._reply_timeout_s):
                self.error = TimeoutError(
                    f"SpireGPUInferenceServer reply timed out after {self._reply_timeout_s:.1f}s "
                    f"(worker {self.worker_id})"
                )
            else:
                ok = self.reply_conn.recv()
                if not ok:
                    self.error = RuntimeError(
                        f"SpireGPUInferenceServer failed for worker {self.worker_id}"
                    )
        except (EOFError, BrokenPipeError, OSError) as exc:
            self.error = RuntimeError(
                f"SpireGPUInferenceServer pipe closed for worker {self.worker_id}: {exc}"
            )
        except BaseException as exc:
            self.error = exc
        finally:
            self._generation += 1
            self._cond.notify_all()

    def evaluate(
        self,
        slot: int,
        model_id: str,
        state: dict[str, np.ndarray],
        mask: np.ndarray,
    ) -> tuple[float, np.ndarray]:
        self.shm_buf.write_request(self.worker_id, slot, state, mask)
        saved_rng = self.release_exec()
        try:
            with self._cond:
                if self.error is not None:
                    raise self.error
                my_gen = self._generation
                self._waiting.setdefault(model_id, []).append(slot)
                self._waiting_total += 1
                if self._waiting_total >= self._active_count:
                    self._flush_locked()
                else:
                    while self._generation == my_gen and self.error is None:
                        self._cond.wait()
                if self.error is not None:
                    raise self.error
                return self.shm_buf.read_response(self.worker_id, slot)
        finally:
            self.acquire_exec(saved_rng)

    def mark_thread_done(self, exc: BaseException | None = None) -> None:
        with self._cond:
            if exc is not None and self.error is None:
                self.error = exc
            self._active_count = max(0, self._active_count - 1)
            if self.error is not None:
                self._cond.notify_all()
            elif self._active_count > 0 and self._waiting_total >= self._active_count:
                self._flush_locked()


class VecRemoteEvaluator:
    """兼容 `TorchEvaluator.evaluate(state, mask)` 接口的槽位绑定代理。"""

    def __init__(self, batcher: CooperativeVecBatcher, slot: int, model_id: str):
        self._batcher = batcher
        self._slot = int(slot)
        self._model_id = model_id

    def evaluate(self, state: dict[str, np.ndarray], mask: np.ndarray) -> tuple[float, np.ndarray]:
        return self._batcher.evaluate(self._slot, self._model_id, state, mask)
