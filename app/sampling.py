# -*- coding: utf-8 -*-
"""档案馆抽卷核验核心算法（不依赖 Flask / 数据库，便于单元测试）。

核验规则（与需求一一对应）：

1. 对底册中每个卷号 v，把 ``种子整数 + ":" + 卷号`` 依次拼接，用 UTF-8
   编码后计算 SHA-256 摘要；
2. 按摘要的十六进制字符串升序排列全部卷号（同摘要再按卷号本身升序，
   保证结果确定、与底册行序无关），取前 N 个即为应抽名单；
3. 核验时把外包方按抽中顺序排列的清单与应抽名单比对，给出漏抽、
   多抽卷号，并核对共有卷号的相对顺序。
"""

from __future__ import annotations

import csv
import hashlib
import io
import math
from dataclasses import dataclass, field, asdict
from typing import Iterable, Sequence

# 试算入口仅支持卷数不超过该上限的底册。
MAX_REGISTRY_SIZE = 2000
# 浮点比较容差：归一化后的概率累计可能有 1e-15 级误差。
_RISK_TOLERANCE = 1e-12

# 第一列若精确命中这些词（或其常见“列名”写法），则视为表头行并跳过。
_HEADER_EXACT = {
    # 中文
    "卷号", "卷", "档案号", "档号", "编号", "文号", "序号",
    "卷宗号", "案卷号", "全宗号",
    # 英文（比较时统一转小写）
    "volume", "vol", "volume_no", "vol_no", "id", "code",
    "serial", "serial_no", "number", "no", "ref", "ref_no",
    "volume id", "volume number",
}


def parse_volume_csv(raw: bytes | str) -> list[str]:
    """解析只含卷号的 CSV，返回去掉首尾空白后的卷号列表。

    - 自动剥离 UTF-8 BOM；
    - 每行取第一个非空单元格作为卷号，完全空白的行跳过；
    - 自动识别并跳过常见的中文/英文表头；
    - 仅去除卷号首尾空白，保留卷号内部字符（不“修正”业务数据）。
    """
    if isinstance(raw, bytes):
        text = raw.decode("utf-8-sig")
    else:
        text = raw.lstrip("﻿")
    reader = csv.reader(io.StringIO(text))
    volumes: list[str] = []
    for row in reader:
        cell = ""
        for candidate in row:
            if candidate and candidate.strip():
                cell = candidate.strip()
                break
        if not cell:
            continue
        if _is_header(cell) and not volumes:
            continue
        volumes.append(cell)
    return volumes


def _is_header(cell: str) -> bool:
    # 精确匹配常见列名；业务卷号（如 “卷-001”“JUAN-001”）不会被误删。
    normalized = cell.strip().lower().replace(" ", "_")
    if normalized in _HEADER_EXACT or cell.strip() in _HEADER_EXACT:
        return True
    return cell.strip().lower() in _HEADER_EXACT


def find_duplicates(items: Sequence[str]) -> list[str]:
    """按重复第二次出现的先后顺序，返回所有出现过多次的值（去重）。"""
    seen: set[str] = set()
    dupes: list[str] = []
    for item in items:
        if item in seen:
            if item not in dupes:
                dupes.append(item)
        else:
            seen.add(item)
    return dupes


def digest_for(seed: int, volume: str) -> str:
    """计算单个卷号的 SHA-256 十六进制摘要。"""
    payload = f"{seed}:{volume}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def sorted_volumes(volumes: Iterable[str], seed: int) -> list[str]:
    """返回按摘要升序（同摘要按卷号升序兜底）排列的全部卷号。"""
    return sorted(volumes, key=lambda v: (digest_for(seed, v), v))


def expected_sample(volumes: Iterable[str], seed: int, quota: int) -> list[str]:
    """按规则取足名额，返回应抽卷号（按抽中顺序排列）。"""
    return sorted_volumes(volumes, seed)[:quota]


@dataclass
class VerificationResult:
    """一次核验的完整结果。"""

    version_id: int | None
    seed: int
    quota: int
    uploaded: list[str]
    duplicates: list[str]
    expected: list[str]
    missing: list[str]          # 应抽未抽，按应抽顺序
    extra: list[str]            # 多抽/不在应抽名单，按上传顺序
    common: list[str]           # 双方共有卷号（应抽顺序）
    order_ok: bool
    inversions: list[list[str]] = field(default_factory=list)
    inversion_more: bool = False
    quota_exceeds_registry: bool = False
    registry_size: int = 0

    @property
    def passed(self) -> bool:
        """通过 = 无重号、无漏抽、无多抽、共有卷号相对顺序一致。"""
        return (not self.duplicates and not self.missing and not self.extra
                and self.order_ok)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["passed"] = self.passed
        return data


def verify(volumes: Sequence[str], uploaded: Sequence[str],
           seed: int, quota: int,
           version_id: int | None = None) -> VerificationResult:
    """对指定底册卷号集合与上传清单执行核验。"""
    duplicates = find_duplicates(uploaded)

    registry_size = len(volumes)
    quota_exceeds = quota > registry_size
    expected = expected_sample(volumes, seed, quota)

    uploaded_set = set(uploaded)
    expected_set = set(expected)

    # 漏抽：应抽名单中未出现在上传清单里的卷号，保持应抽顺序。
    missing = [v for v in expected if v not in uploaded_set]
    # 多抽：上传清单中不在应抽名单里的卷号，保持上传出现顺序。
    extra: list[str] = []
    for v in uploaded:
        if v not in expected_set and v not in extra:
            extra.append(v)

    # 共有卷号：以应抽顺序为基准，另取其在上传清单中的位置比较相对顺序。
    common = [v for v in expected if v in uploaded_set]
    position = {v: i for i, v in enumerate(uploaded)}
    inversions: list[list[str]] = []
    order_ok = True
    for a, b in zip(common, common[1:]):
        if position[a] > position[b]:
            order_ok = False
            if len(inversions) < 100:
                inversions.append([a, b])
    inversion_more = not order_ok and len(inversions) >= 100

    return VerificationResult(
        version_id=version_id,
        seed=seed,
        quota=quota,
        uploaded=list(uploaded),
        duplicates=duplicates,
        expected=expected,
        missing=missing,
        extra=extra,
        common=common,
        order_ok=order_ok,
        inversions=inversions,
        inversion_more=inversion_more,
        quota_exceeds_registry=quota_exceeds,
        registry_size=registry_size,
    )


def find_matching_versions(candidates: Sequence[tuple[int, Sequence[str]]],
                           uploaded: Sequence[str], seed: int,
                           quota: int) -> list[dict]:
    """在候选旧版底册中，找出能按原顺序抽出这份清单的版本。

    candidates: (版号, 该版卷号列表) 的序列。
    仅当某版的应抽名单与上传清单**完全相等且顺序一致**时才命中。
    """
    matches: list[dict] = []
    for version_id, volumes in candidates:
        sample = expected_sample(volumes, seed, quota)
        if sample == list(uploaded):
            matches.append({
                "version_id": version_id,
                "registry_size": len(volumes),
                "quota_exceeds_registry": quota > len(volumes),
            })
    return matches


# =========================================================================
# 抽检方案试算：等概率不放回抽样（超几何分布）
#
# 底册 N 卷，其中 D 卷整册缺页；从 N 卷中等概率不放回抽 n 卷，
# 抽到的缺页卷数 X 服从超几何分布：
#
#     P(X = k) = C(D,k) C(N-D, n-k) / C(N,n)
#
# 合格质量档 D0：误拒概率 = P(X > c)（合格批被判不合格）
# 不合格质量档 D1：误收概率 = P(X <= c)（不合格批被判合格）
# 取同时满足两项概率上限的最小名额 n；名额相同取最小容许数 c。
# =========================================================================


def _log_comb(a: int, b: int) -> float:
    """log C(a, b)，参数非法时返回 -inf（对应组合数 0）。"""
    if b < 0 or b > a or a < 0:
        return float("-inf")
    return (math.lgamma(a + 1) - math.lgamma(b + 1)
            - math.lgamma(a - b + 1))


def hypergeom_pmf(n: int, d: int, n_pop: int) -> list[float]:
    """超几何分布的完整概率质量函数（索引即缺页卷数 k）。

    返回长度 n+1 的数组 pmf，pmf[k] = P(X=k)，全部概率归一化到和为 1。
    从众数点出发、用相邻项比值递推，避免大组合数直接相除的精度问题。
    """
    if n_pop <= 0 or not 0 <= n <= n_pop or not 0 <= d <= n_pop:
        raise ValueError("超几何分布参数越界")
    pmf = [0.0] * (n + 1)
    if d == 0:
        pmf[0] = 1.0
        return pmf

    lo = max(0, n - (n_pop - d))
    hi = min(n, d)

    # 众数 floor((n+1)(D+1)/(N+2))，截断到支撑区间，作为递推锚点。
    mode = (n + 1) * (d + 1) // (n_pop + 2)
    mode = min(hi, max(lo, mode))
    log_denom = _log_comb(n_pop, n)
    anchor = math.exp(
        _log_comb(d, mode) + _log_comb(n_pop - d, n - mode) - log_denom
    )
    pmf[mode] = anchor

    # 由 k 向 k+1：P(k+1)/P(k)
    #   = ((D-k)/(k+1)) * ((n-k)/(N-D-n+k+1))
    for k in range(mode, hi):
        denom = (k + 1) * (n_pop - d - n + k + 1)
        if denom <= 0:
            break
        pmf[k + 1] = pmf[k] * ((d - k) * (n - k)) / denom

    # 由 k 向 k-1：P(k-1)/P(k)
    #   = (k/(D-k+1)) * ((N-D-n+k)/(n-k+1))
    for k in range(mode, lo, -1):
        denom = (d - k + 1) * (n - k + 1)
        if denom <= 0:
            break
        pmf[k - 1] = pmf[k] * (k * (n_pop - d - n + k)) / denom

    total = sum(pmf)
    if total > 0:
        pmf = [p / total for p in pmf]
    return pmf


def hypergeom_cdf(c: int, n: int, d: int, n_pop: int) -> float:
    """P(X <= c)；c 低于支撑区间返回 0，高于支撑区间返回 1。"""
    if n_pop <= 0 or not 0 <= n <= n_pop or not 0 <= d <= n_pop:
        raise ValueError("超几何分布参数越界")
    lo = max(0, n - (n_pop - d))
    hi = min(n, d)
    if c < lo:
        return 0.0
    if c >= hi:
        return 1.0
    pmf = hypergeom_pmf(n, d, n_pop)
    return min(1.0, sum(pmf[: c + 1]))


def producer_risk(n: int, c: int, n_pop: int, d0: int) -> float:
    """合格质量档（D0 卷缺页）抽到超过容许数 c 的概率：P(X > c)。"""
    return 1.0 - hypergeom_cdf(c, n, d0, n_pop)


def consumer_risk(n: int, c: int, n_pop: int, d1: int) -> float:
    """不合格质量档（D1 卷缺页）抽到不超过容许数 c 的概率：P(X <= c)。"""
    return hypergeom_cdf(c, n, d1, n_pop)


def parse_probability(raw: str, field_label: str) -> float:
    """解析概率上限：支持 0.05 这类小数，也支持 5%、5 这类百分数写法。

    百分数一律按“除以 100”处理；返回 (0, 1) 闭区间内的浮点概率。
    """
    text = (raw or "").strip()
    if not text:
        raise ValueError(f"请填写{field_label}")
    percent = text.endswith("%")
    if percent:
        text = text[:-1].strip()
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(f"{field_label}必须是数字（可带百分号）") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{field_label}必须是 0 到 1 之间的概率（或 0% 到 100%）")
    if percent:
        value /= 100.0
    elif value > 1.0:
        # 不带百分号却大于 1，按百分数解释，降低录入门槛。
        value /= 100.0
    if not 0.0 < value < 1.0:
        raise ValueError(f"{field_label}必须严格介于 0 与 1 之间（0% 与 100% 之间）")
    return value


def parse_positive_int(raw: str, field_label: str,
                       upper: int | None = None) -> int:
    """解析正整数表单字段，可选上界（含）。"""
    text = (raw or "").strip()
    try:
        value = int(text)
    except ValueError as exc:
        raise ValueError(f"{field_label}必须是整数") from exc
    if value <= 0:
        raise ValueError(f"{field_label}必须是正整数")
    if upper is not None and value > upper:
        raise ValueError(f"{field_label}不能超过 {upper}")
    return value


@dataclass
class SamplingPlan:
    """一次抽检方案试算的输入与结果（可 JSON 序列化，便于留痕）。"""

    registry_size: int
    d0: int
    d1: int
    alpha_limit: float
    beta_limit: float
    n: int
    c: int
    alpha_actual: float
    beta_actual: float
    feasible: bool = True

    def to_dict(self) -> dict:
        return asdict(self)


def find_min_plan(registry_size: int, d0: int, d1: int,
                  alpha_limit: float, beta_limit: float) -> SamplingPlan:
    """求满足两项概率上限的最小方案。

    遍历名额 n = 1..N；对每个 n，容许数 c 从 0 起取第一个可行值，
    因此命中的首个 (n, c) 即“最小名额，名额相同最小容许数”。
    超几何 CDF 随 c 单调，c 不可行（误收超标）时直接试下一个 c。
    """
    n_pop = registry_size
    if n_pop > MAX_REGISTRY_SIZE or n_pop <= 0:
        raise ValueError(f"试算仅支持 1 到 {MAX_REGISTRY_SIZE} 卷的底册")
    if not 0 <= d0 < d1 <= n_pop:
        raise ValueError("不合格档缺页卷数必须高于合格档，且均在底册卷数范围内")
    if not 0.0 < alpha_limit < 1.0 or not 0.0 < beta_limit < 1.0:
        raise ValueError("两项概率上限必须严格介于 0 与 1 之间")

    # 每个名额 n 只访问一次，无需缓存；逐 n 计算两档 pmf，整体内存 O(N)。
    for n in range(1, n_pop + 1):
        pmf0 = hypergeom_pmf(n, d0, n_pop)
        pmf1 = hypergeom_pmf(n, d1, n_pop)
        cum0 = 0.0
        cum1 = 0.0
        for c in range(n + 1):
            cum0 += pmf0[c]
            cum1 += pmf1[c]
            alpha = 1.0 - cum0          # P(X > c | D0)，随 c 递减
            beta = cum1                 # P(X <= c | D1)，随 c 递增
            if alpha > alpha_limit + _RISK_TOLERANCE:
                continue  # 误拒超标：容许数太小，放宽 c 再试。
            # 至此误拒已达标；c 从小到大遍历，首个可行 c 即最小容许数。
            if beta <= beta_limit + _RISK_TOLERANCE:
                return SamplingPlan(
                    registry_size=n_pop, d0=d0, d1=d1,
                    alpha_limit=alpha_limit, beta_limit=beta_limit,
                    n=n, c=c,
                    alpha_actual=max(0.0, alpha),
                    beta_actual=min(1.0, beta),
                )
            break  # 误拒达标但误收超标：更大的 c 误收只会更高，换 n。

    # 理论上 n=N、D0 <= c < D1 必然可行；保留防御性分支。
    raise RuntimeError("不存在满足两项概率上限的抽检方案")
