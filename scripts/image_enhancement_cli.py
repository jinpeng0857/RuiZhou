"""集中定义分块和失败重试共用的图片增强 CLI 参数。"""

import argparse

from qy_rag.schemas.image_enhancement import ImageEnhancementSettings


_FIELDS = (
    ("upscale_threshold", int, "放大小图的最长边阈值（像素）"),
    ("upscale_factor", float, "小图放大倍数；设为 1 可关闭放大"),
    ("contrast", float, "对比度增强系数；1 表示保持原值"),
    ("brightness", float, "亮度增强系数；1 表示保持原值"),
    ("sharpen_radius", float, "锐化半径；0 可关闭锐化"),
    ("sharpen_percent", int, "锐化强度；0 可关闭锐化"),
    ("sharpen_threshold", int, "锐化阈值"),
)


def add_image_enhancement_arguments(parser: argparse.ArgumentParser) -> None:
    """向 CLI 添加增强参数，并使用当前图像增强值作为默认值。"""
    defaults = ImageEnhancementSettings()
    for field, value_type, help_text in _FIELDS:
        default = getattr(defaults, field)
        option = f"--enhancement-{field.replace('_', '-')}"
        parser.add_argument(option, dest=f"enhancement_{field}", type=value_type,
                            default=default, help=f"{help_text}（默认：{default}）")


def image_enhancement_settings_from_args(args: argparse.Namespace) -> ImageEnhancementSettings:
    """把已解析的 CLI 参数验证为图片增强设置。"""
    values = {field: getattr(args, f"enhancement_{field}") for field, *_ in _FIELDS}
    return ImageEnhancementSettings(**values)


def image_enhancement_cli_args(settings: ImageEnhancementSettings) -> list[str]:
    """将验证后的设置转为可转发给子 CLI 的参数列表。"""
    return [argument for field, *_ in _FIELDS
            for argument in (f"--enhancement-{field.replace('_', '-')}",
                             str(getattr(settings, field)))]
