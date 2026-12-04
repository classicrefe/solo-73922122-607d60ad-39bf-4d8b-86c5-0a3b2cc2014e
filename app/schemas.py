"""Pydantic 请求/响应模型（整数升数，闭区间）。"""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, model_validator


class BackfillRequest(BaseModel):
    direction: Literal["in", "out"] = Field(
        description="in=回水（向蓄水池注水），out=取水（从蓄水池放水）"
    )
    amount_lo: int = Field(ge=0, description="取/回水量下界（整数升，闭区间）")
    amount_hi: int | None = Field(
        default=None, ge=0, description="取/回水量上界；缺省等于 amount_lo"
    )
    measured_after: int | None = Field(
        default=None, ge=0, description="可选：操作后实测池量（整数升）"
    )

    @model_validator(mode="after")
    def _check_interval(self) -> BackfillRequest:
        hi = self.amount_lo if self.amount_hi is None else self.amount_hi
        if hi < self.amount_lo:
            raise ValueError("amount_hi 不能小于 amount_lo")
        object.__setattr__(self, "amount_hi", hi)
        return self


# 溢水补记字段的兼容别名：不同调用方可能用 total_poured/poured 等命名。
_POUR_ALIASES = AliasChoices(
    "poured_total", "total_poured", "poured", "inlet_total",
    "pour_total", "total_inflow", "poured_liters",
)
_OVERFLOW_LO_ALIASES = AliasChoices(
    "overflow_lo", "overflow_amount_lo", "spill_lo", "spill_amount_lo",
)
_OVERFLOW_HI_ALIASES = AliasChoices(
    "overflow_hi", "overflow_amount_hi", "spill_hi", "spill_amount_hi",
)


class OverflowRequest(BaseModel):
    """溢水补记：填写倒入池口的总量；量过桶可附本笔溢水量闭区间。"""

    poured_total: int = Field(
        ge=0,
        validation_alias=_POUR_ALIASES,
        description="本笔补水倒入池口的总量（整数升，精确值）",
        examples=[450],
    )
    overflow_lo: int | None = Field(
        default=None,
        ge=0,
        validation_alias=_OVERFLOW_LO_ALIASES,
        description="回收桶测得的本笔溢水量下界（整数升闭区间；附区间时填写）",
        examples=[180],
    )
    overflow_hi: int | None = Field(
        default=None,
        ge=0,
        validation_alias=_OVERFLOW_HI_ALIASES,
        description="回收桶测得的本笔溢水量上界；缺省等于 overflow_lo（单点）",
        examples=[220],
    )
    measured_after: int | None = Field(
        default=None,
        ge=0,
        description="可选：本笔补水后实测池量（整数升）；后续其他实测同样约束本笔溢水",
    )

    @model_validator(mode="after")
    def _check_overflow_interval(self) -> OverflowRequest:
        if self.overflow_lo is None and self.overflow_hi is None:
            return self
        lo = self.overflow_lo if self.overflow_lo is not None else self.overflow_hi
        hi = self.overflow_hi if self.overflow_hi is not None else self.overflow_lo
        assert lo is not None and hi is not None
        if hi < lo:
            raise ValueError("overflow_hi 不能小于 overflow_lo")
        object.__setattr__(self, "overflow_lo", lo)
        object.__setattr__(self, "overflow_hi", hi)
        return self


class IntakeRequest(BaseModel):
    lock_id: Literal[1, 2] = Field(description="申请取水的船闸：1 或 2")
    amount: int = Field(gt=0, description="所需整数升数，必须为正数")


class CorrectionRequest(BaseModel):
    """更正请求：更正普通补记用 direction/amount_lo/amount_hi；
    更正溢水补记用 poured_total/overflow_lo/overflow_hi。两类字段按
    目标流水类型分别校验。"""

    # 普通补记更正字段（旧接口形态，保持必填语义由服务层按目标类型校验）
    direction: Literal["in", "out"] | None = Field(
        default=None, description="更正后的方向：in=回水，out=取水（普通补记）"
    )
    amount_lo: int | None = Field(default=None, ge=0)
    amount_hi: int | None = Field(default=None, ge=0)
    measured_after: int | None = Field(default=None, ge=0)

    # 溢水补记更正字段
    poured_total: int | None = Field(
        default=None, ge=0, validation_alias=_POUR_ALIASES
    )
    overflow_lo: int | None = Field(
        default=None, ge=0, validation_alias=_OVERFLOW_LO_ALIASES
    )
    overflow_hi: int | None = Field(
        default=None, ge=0, validation_alias=_OVERFLOW_HI_ALIASES
    )

    @model_validator(mode="after")
    def _check_intervals(self) -> CorrectionRequest:
        if self.amount_lo is not None:
            hi = self.amount_lo if self.amount_hi is None else self.amount_hi
            if hi < self.amount_lo:
                raise ValueError("amount_hi 不能小于 amount_lo")
            object.__setattr__(self, "amount_hi", hi)
        elif self.amount_hi is not None:
            object.__setattr__(self, "amount_lo", self.amount_hi)

        if self.overflow_lo is not None or self.overflow_hi is not None:
            lo = self.overflow_lo if self.overflow_lo is not None else self.overflow_hi
            hi = self.overflow_hi if self.overflow_hi is not None else self.overflow_lo
            assert lo is not None and hi is not None
            if hi < lo:
                raise ValueError("overflow_hi 不能小于 overflow_lo")
            object.__setattr__(self, "overflow_lo", lo)
            object.__setattr__(self, "overflow_hi", hi)
        return self


class ResetRequest(BaseModel):
    capacity: int = Field(gt=0, description="池容量（整数升）")
    initial_level: int = Field(ge=0, description="初始水量（整数升）")

    @model_validator(mode="after")
    def _check_level(self) -> ResetRequest:
        if self.initial_level > self.capacity:
            raise ValueError("初始水量不能超过池容量")
        return self
