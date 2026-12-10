"""生成「上新卡片」预览图（一件商品一张卡，含跳转按钮 + 明文网址）。

路径：hub/feishu_card_preview.png —— online_test.py 默认用它当测试图。
"""
import os
import sys

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "py"))

W, H = 960, 600
BG = (18, 20, 24)
CARD = (32, 36, 44)
ACCENT = (51, 112, 255)
TEXT = (232, 236, 244)
MUTED = (143, 149, 158)
PRICE = (255, 196, 84)
LINK = (150, 190, 255)

img = Image.new("RGB", (W, H), BG)
d = ImageDraw.Draw(img)


def font(size, bold=False):
    for name in (("msyhbd.ttc" if bold else "msyh.ttc"), "simhei.ttf", "arial.ttf"):
        p = os.path.join(r"C:\Windows\Fonts", name)
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


f_h1 = font(32, True)
f_h2 = font(26, True)
f_body = font(19)
f_small = font(16)
f_link = font(15)

TAG = "園田智代子"
ITEM_ID = "m12345678901"
PRICE_TXT = "¥3,200"
TITLE = "【新品】園田智代子 アクスタ 未開封"
CREATED = "2026-12-07 16:52"
URL = "https://jp.mercari.com/item/" + ITEM_ID

# 卡片外框
d.rounded_rectangle([40, 36, W - 40, H - 40], 18, fill=CARD)
# 标题条
d.rounded_rectangle([40, 36, W - 40, 128], 18, fill=ACCENT)
d.rectangle([40, 110, W - 40, 128], fill=ACCENT)
d.text((68, 56), f"{TAG} · Mercari 上新", font=f_h1, fill=(255, 255, 255))

# 商品图占位
d.rounded_rectangle([68, 160, 308, 400], 12, fill=(58, 64, 76))
d.text((150, 268), "商品图", font=f_body, fill=MUTED)

# 价格 + 标题
d.text((336, 168), PRICE_TXT, font=f_h2, fill=PRICE)
# 标题两行
line1, line2 = TITLE[:22], TITLE[22:]
d.text((336, 212), line1, font=f_body, fill=TEXT)
if line2:
    d.text((336, 242), line2, font=f_body, fill=TEXT)

# 元信息
d.text((336, 292), f"上新 {CREATED}　·　商品号 {ITEM_ID}", font=f_small, fill=MUTED)

# 一键跳转按钮
d.rounded_rectangle([336, 330, 556, 372], 10, fill=ACCENT)
d.text((360, 341), "一键打开商品页", font=f_body, fill=(255, 255, 255))

# 明文商品网址
d.text((336, 390), "商品网址", font=f_small, fill=MUTED)
d.text((336, 414), URL, font=f_link, fill=LINK)

# 脚注
d.text((68, H - 84), "一件商品一张卡片 · 不合并 · 点按钮或复制网址直达 mercari 商品页",
       font=f_small, fill=MUTED)

out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "feishu_card_preview.png")
img.save(out, "PNG")
print(out, os.path.getsize(out), "bytes")
