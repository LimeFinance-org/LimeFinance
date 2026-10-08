# -*- coding: utf-8 -*-
"""裁剪 TUTUSDT.png 的几个区域，用于人工检查标注是否重叠。"""
from PIL import Image

src = r"c:\Users\baby\Desktop\LimeFinance\s1\结果图\TUTUSDT.png"
out = r"c:\Users\baby\Desktop\LimeFinance\s1\结果图\_check"
import os
os.makedirs(out, exist_ok=True)
im = Image.open(src)
W, H = im.size
print("原图", W, H)

regions = {
    "crop_top_mid": (int(W*0.30), 0, int(W*0.36), int(H*0.30)),      # 上方标注区
    "crop_bot_mid": (int(W*0.30), int(H*0.70), int(W*0.36), H),      # 下方标注区
    "crop_full_mid": (int(W*0.30), 0, int(W*0.36), H),               # 中段全高
    "crop_top_start": (int(W*0.50), 0, int(W*0.56), int(H*0.30)),
}
for name, box in regions.items():
    c = im.crop(box)
    c = c.resize((c.width*2, c.height*2), Image.LANCZOS)
    p = os.path.join(out, name + ".png")
    c.save(p)
    print("saved", p, c.size)