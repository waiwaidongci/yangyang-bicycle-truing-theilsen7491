"""Input contract for 社区车队车圈校正工位排程."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-bicycle-truing-theilsen'
TITLE = '社区车队车圈校正工位排程'
METHOD = '多元 Theil–Sen 稳健回归'
TEAM = '梭湾社区车队四席自修车坊'
WORKFLOW = '进站时记录车圈横摆、跳动和张力离散度。旧工位表统一预留半小时，深圈换夹具时常超时，夹死的调辐帽又会拉高后续工单的平均估时。'
DOWNSTREAM = '交给工位管理员一份按交车倒计时排序的台架分派和保守时长，单列超出历史测量范围的工单。'
RESOURCE = 'wheel-truing-tickets'
SAMPLE_FILE = 'suowan-wheel-bench-W6.csv'
MIN_ROWS = 35


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    lateral_mm: float = Field(ge=0, le=12)
    radial_mm: float = Field(ge=0, le=12)
    tension_cv_pct: float = Field(ge=0, le=100)
    deep_rim: int = Field(ge=0, le=1)
    due_hours: float = Field(ge=0, le=96)
    bench_minutes: float = Field(ge=0, le=180)
    observed: int = Field(ge=0, le=1)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    prediction_quantile: float = Field(0.85, ge=0.75, le=0.95)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    return rows
