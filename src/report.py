"""Build one self-contained HTML viewer; no map service or internet dependency."""

import base64
import colorsys
import json
from html import escape
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image

RAMP = np.array(
    [[42, 60, 114], [48, 112, 163], [49, 158, 170], [113, 192, 155], [202, 214, 135], [246, 189, 110], [207, 104, 61]],
    dtype="f8",
)
STRIPS = [
    "#46c7c3",
    "#ffb453",
    "#a99afa",
    "#8dcc64",
    "#f47d91",
    "#67aceb",
    "#dfb7ef",
    "#47a889",
    "#c1c851",
    "#e19676",
    "#93b4bd",
    "#e6ddae",
    "#b78dc1",
    "#95d1ff",
    "#cc9d7e",
    "#f37455",
    "#dcdacd",
    "#ec80df",
]


def strip_colors(lines):
    values = {}
    for i, line in enumerate(lines):
        if i < len(STRIPS):
            value = STRIPS[i]
        else:
            rgb = colorsys.hls_to_rgb((i * 0.61803398875) % 1.0, 0.63, 0.71)
            value = "#" + bytes(round(x * 255) for x in rgb).hex()
        values[line["strip"]] = value
    return values


def difference_layer(folder, cross):
    import rasterio

    with rasterio.open(folder / "height_difference.tif") as source:
        dz = source.read(1)
        extent = list(source.bounds)
    mask = np.isfinite(dz)
    limit = max(0.001, float(cross["p95_abs_m"]))
    color = np.array([[37, 97, 170], [119, 185, 223], [245, 246, 236], [247, 176, 98], [184, 68, 35]])
    levels = np.clip(dz[mask] / limit, -1, 1)
    image = np.zeros((*dz.shape, 4), dtype="u1")
    for i in range(3):
        image[mask, i] = np.rint(np.interp(levels, np.linspace(-1, 1, 5), color[:, i])).astype("u1")
    image[mask, 3] = 255
    return dict(low=-limit, high=limit, extent=extent, png=png(image), ramp=color.tolist())


def ramp():
    x = np.linspace(0, 1, 256)
    return np.stack([np.interp(x, np.linspace(0, 1, len(RAMP)), col) for col in RAMP.T], axis=1).round().astype("u1")


def png(pixels):
    image = Image.fromarray(pixels)
    image.thumbnail((2300, 1850), Image.Resampling.BOX)
    buffer = BytesIO()
    image.save(buffer, format="PNG", compress_level=4)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def raster_layers(grid, colors, strip_map):
    result = {}
    image = np.zeros((*grid.shape, 4), "u1")
    mask = grid.valid
    image[mask, 3] = 255
    for name, data in [
        ("height", grid.height),
        ("intensity", grid.intensity),
        ("coverage", grid.coverage),
        ("strip", grid.owner),
    ]:
        a = data[mask]
        if name == "strip":
            image[mask, :3] = strip_map[a]
            low, high = a.min(), a.max()
        else:
            if name == "coverage":
                low, high = 1, a.max()
            else:
                low, high = np.percentile(a, [1, 99])
            fraction = np.clip((a.astype("f4") - low) / max(float(high - low), 1e-7), 0, 1)
            levels = np.rint(255 * fraction).astype("u1")
            if name == "intensity":
                image[mask, :3] = levels[:, None]
            else:
                image[mask, :3] = colors[levels]
        result[name] = dict(low=float(low), high=float(high), png=png(image))
    return result


def make_report(folder, info, grid, samples):
    palette = ramp()
    entries = strip_colors(info["strips"])
    strip_map = np.zeros((65536, 3), dtype="u1")
    for k, value in entries.items():
        strip_map[k] = list(bytes.fromhex(value[1:]))
    layers = raster_layers(grid, palette, strip_map)
    points = np.empty_like(samples, dtype="<i4")
    points[:, 0] = np.rint((samples[:, 0] - grid.x0) * 1000)
    points[:, 1] = np.rint((samples[:, 1] - grid.y1) * 1000)
    points[:, 2] = np.rint(samples[:, 2] * 1000)
    points[:, 3:] = np.rint(samples[:, 3:])
    context = {
        "info": info,
        "layers": layers,
        "colors": palette.tolist(),
        "strips": entries,
        "sample": base64.b64encode(points.tobytes()).decode("ascii"),
    }
    write_viewer(folder, context)


def write_viewer(folder, context, output="report.html"):
    info = context["info"]
    if "legs" in info:
        context["layers"]["difference"] = difference_layer(folder, info["cross"])
    data = json.dumps(context, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    template = Path(__file__).with_name("viewer.html").read_text(encoding="utf8")
    if "legs" in info:
        links = [
            '<a href="strip_sources.csv" download>航带来源表</a>',
            '<a href="height_difference.tif" download>两架次高差</a>',
        ]
        details = []
        for leg in info["legs"]:
            base = "../../runs/" + escape(leg["directory"], quote=True) + "/"
            name = escape(leg["flight"][-5:])
            links.append(f'<a href="{base}report.html">架次 {name}</a>')
            links.append(f'<a href="{base}trajectory.out" download>轨迹 {name}</a>')
            details.append(f"航带 {leg['first']:02d}–{leg['last']:02d} 来自 {name}（{escape(leg['site'])}）")
        text = "，".join(details) + "。"
        cross = info["cross"]
        text += (
            f"两架次共有 {cross['cells']:,} 个实测格网。后一架次减前一架次的高差中位数为 "
            f"{100 * cross['median_second_minus_first_m']:+.2f} 厘米，绝对高差中位数为 "
            f"{100 * cross['median_abs_m']:.2f} 厘米。各自保留轨迹，没有在飞行间隙插值。"
        )
        if info.get("leveling"):
            join = info.get("cross_profile", {})
            if join.get("applied"):
                curves = [name for key, name in (("nodes", "横向"), ("along_nodes", "沿航向")) if join.get(key)]
                text += (
                    f"以架次 {escape(join['reference'][-5:])} 为相对高程参考。"
                    f"架次 {escape(join['target'][-5:])} 整体改正 {100 * join['offset_m']:+.1f} 厘米"
                    + (f"，共同范围内再按{'和'.join(curves)}剩余高差曲线改正。" if curves else "。")
                    + "该高差用于检查拼接一致性，不能代表绝对精度。"
                )
            else:
                text += "未采用额外的跨架次高程改正。"
        else:
            text += "保留两架次的原始解算坐标。"
        anchor = '<a href="trajectory.out" download>轨迹 OUT</a><a href="trajectory.csv" download>轨迹 CSV</a>'
        template = template.replace(anchor, "".join(links))
        template = template.replace(
            '<div id="lines"></div>', '<p style="font-size:12px;color:#526e70">' + text + '</p><div id="lines"></div>'
        )
    (folder / output).write_text(template.replace("__PAYLOAD__", data.replace("<", "\\u003c")), encoding="utf8")
