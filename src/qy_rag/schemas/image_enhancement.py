"""图片展示副本增强参数。"""

from pydantic import BaseModel, ConfigDict, Field


class ImageEnhancementSettings(BaseModel):
    """控制小图放大、对比度、亮度和锐化的可复现参数。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    upscale_threshold: int = Field(default=1000, ge=1)
    upscale_factor: float = Field(default=2.0, ge=1.0, le=8.0)
    contrast: float = Field(default=1.0, ge=0)
    brightness: float = Field(default=1.0, ge=0)
    sharpen_radius: float = Field(default=1.2, ge=0)
    sharpen_percent: int = Field(default=130, ge=0, le=500)
    sharpen_threshold: int = Field(default=2, ge=0)
