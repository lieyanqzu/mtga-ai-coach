"""从 GPT娘的 MIT 美术素材生成高分辨率桌宠表情图。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def main() -> None:
    """读取上游素材目录，按原始坐标合成立绘，并保留来源及许可。"""
    parser = argparse.ArgumentParser(description="生成万智牌白龙助手桌宠素材")
    parser.add_argument("--source", type=Path, required=True, help="gpt-niang 源码目录")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "src/mtga_coach/assets/gpt_niang",
        help="输出目录",
    )
    args = parser.parse_args()
    from PIL import Image, ImageChops, ImageOps

    model = json.loads((args.source / "model.json").read_text(encoding="utf-8"))
    view_x, view_y, view_w, view_h = model["view"]
    scale = 5
    canvas_size = round(view_w * scale), round(view_h * scale)
    parts = sorted(
        (part for part in model["parts"] if not part["tex"].startswith("seat_")),
        key=lambda part: part["z"],
    )
    expressions = {
        "neutral": "neutral",
        "thinking": "thinking",
        "warning": "worried",
        "happy": "happy",
        "wink": "wink",
        "determined": "determined",
        "blink": "closed",
        "sleep": "sleep",
    }
    textures = args.source / "retarget_prototype"
    with Image.open(textures / "face_mask.png") as source:
        face_mask = source.convert("RGBA").getchannel("A")
    images = {}
    for name, expression in expressions.items():
        canvas = Image.new("RGBA", canvas_size)
        for part in parts:
            texture = part["tex"]
            filename = f"face_{expression}.png" if texture == "face" else f"{texture}.png"
            with Image.open(textures / filename) as source:
                image = source.convert("RGBA")
            if texture == "face":
                image.putalpha(ImageChops.multiply(image.getchannel("A"), face_mask))
            u0, v0, u1, v1 = part["uvBox"]
            image = image.crop(
                (
                    round(u0 * image.width),
                    round(v0 * image.height),
                    round(u1 * image.width),
                    round(v1 * image.height),
                )
            )
            x, y, width, height = part["box"]
            image = image.resize(
                (round(width * scale), round(height * scale)), Image.Resampling.LANCZOS
            )
            canvas.alpha_composite(
                image, (round((x - view_x) * scale), round((y - view_y) * scale))
            )
        images[name] = canvas

    # 所有表情共用裁剪框和尺寸，切换时保持头部、脚底及拖动位置稳定。
    bounds = images["neutral"].getchannel("A").getbbox()
    if bounds is None:
        raise ValueError("合成结果为空，请检查上游素材")
    args.output.mkdir(parents=True, exist_ok=True)
    for name, image in images.items():
        image = ImageOps.contain(image.crop(bounds), (624, 792), Image.Resampling.LANCZOS)
        sprite = Image.new("RGBA", (660, 840))
        sprite.alpha_composite(image, ((660 - image.width) // 2, 816 - image.height))
        sprite.save(args.output / f"{name}.png", optimize=True)
    (args.output / "LICENSE.txt").write_bytes((args.source / "LICENSE").read_bytes())
    commit_path = args.source / "UPSTREAM_COMMIT.txt"
    commit = commit_path.read_text().strip() if commit_path.is_file() else "使用的上游源码版本"
    (args.output / "NOTICE.txt").write_text(
        "GPT娘 · 白龙美术素材\n"
        "来源：https://github.com/suhong11300/gpt-niang\n"
        f"上游版本：{commit}\n"
        "Copyright (c) 2026 GPT娘 · 白龙 figure pack contributors\n"
        "使用范围：model.json 中的坐标，以及 retarget_prototype 中的 MIT 立绘与表情素材。\n"
        "本项目使用独立的 Qt 逐像素透明动画；不包含上游 native/figure.js 控制器。\n"
        "许可全文见 LICENSE.txt；其中 native/figure.js 的 AGPL 例外针对上游该文件。\n"
        "生成方式：uv run --no-project --with pillow python scripts/build_pet_assets.py --source <上游目录>\n",
        encoding="utf-8",
    )
    print(f"已生成 {len(images)} 张表情图及许可说明：{args.output}")


if __name__ == "__main__":
    main()
