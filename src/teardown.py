# -*- coding: utf-8 -*-
"""teardown.py — 競品直式短片一鍵拆解（2026-07-28）

一個指令把任何一支直式短片拆成可比較的數據：
    python teardown.py <影片或資料夾> [--band bottom|top|auto]

輸出：刀速/刀距分布、字幕換句速率、**自動抽出的字幕腳本**、語速（有旁白時）、LUFS。

## 為什麼是這個工具而不是「OCR 自動寫字幕」

2026-07-28 實測（`references/competitor-vertical-teardown-2026.md` §16）：
  - **燒錄字幕** OCR 準確率 0.92-1.00（`一大盒美國牛雪花` 0.96 / `只要557` 1.00）
  - **實景招牌/標價牌** 準確率 ≈ 0（4 張裁切圖：1 張全錯、3 張零輸出）
  - 而且錯的時候**信心值仍有 0.85-0.92** → 無法用門檻擋掉

所以 OCR **不可以**用來自動生成自家 Shorts 的品名字幕（S-J 那條仍然要人讀畫面，
讀不到就不編——機器編出錯品名 = M10 級事故，比沒有更糟）。
但它非常適合反過來用：**把別人已經燒好的字幕讀回來**，讓競品拆解從
「逐幀人眼看 60 格接觸表」變成「拿到腳本再抽查」。

簡繁混雜是 OCR 模型的字典偏誤（實測 8 例錯 6 例是簡體），`opencc s2twp` 可修掉約 8 成；
剩下的是真誤認（属害/墩到/代們），**特徵是讀起來就不像話**，人工複核抓得到。

依賴：rapidocr-onnxruntime（~25MB，無 torch/paddle）、opencc-python-reimplemented。
兩者缺任一都只降級不崩潰（跳過 OCR 段，節奏量測照跑）。
cp950 安全：print 全 ASCII 標籤；I/O utf-8。
"""
from __future__ import annotations

import argparse
import glob
import os
import statistics as st
import subprocess
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# 字幕帶（比例值，任何解析度通用）：(起始高度比, 帶高比, 右緣裁掉比)
# ⚠️ 預設是 wide 而不是精準窄帶 —— 2026-07-28 實測發現**字幕位置在片內會移動**
# （某支片 t=6 在 24-27%、t=12 掉到 30%），窄帶會靜默漏掉整段字幕而且不報錯。
# 右緣裁 18% 是為了避開 IG/FB 右欄按鈕列（讚數/留言數會被 OCR 讀成字幕）。
BANDS = {
    "wide":   (0.12, 0.66, 0.18),   # 狀態列以下、帳號列以上，全部掃
    "bottom": (0.58, 0.20, 0.18),
    "top":    (0.12, 0.24, 0.18),
    "mid":    (0.42, 0.24, 0.18),
}


# 換句÷剪點 高於這個倍數 → 判定「節奏主體是字幕」。
# 校準基礎與樣本分布見 knowledge/vertical-teardown-method.md §3。
CAPTION_DRIVEN_RATIO = 1.15

# 選配套件（缺了只降級）
OPTIONAL_PKGS = ("rapidocr-onnxruntime", "opencc-python-reimplemented")


def rhythm_stats(timestamps, duration):
    """把一串事件時間戳（秒）變成可跨片比較的節奏統計。

    `timestamps` 可以是剪點（`cuts()` 的輸出）、換句時間（`caption_track()` 的
    第一欄），或你用 `knowledge/vertical-teardown-method.md` §2 的 ffprobe
    指令自己導出來的任何時間戳。純 Python，不需要 ffmpeg 也不需要影片。

    回傳 dict：
        n           事件數
        per_min     每分鐘幾次（duration <= 0 時為 0.0）
        gaps        相鄰間隔 list（長度 n-1）
        gap_median  中位間隔（不足兩點時 None）
        gap_stdev   間隔母體標準差（不足三點時 0.0；不足兩點 None）
        gap_min / gap_max

    **為什麼要看標準差**：中位刀距 1.1s 可能是「機械地每 1.1 秒一刀」，
    也可能是「0.4s 和 3s 交替」。這兩種片給人的感覺完全不同，
    只看中位數會混成同一種。
    """
    ts = sorted(float(t) for t in timestamps)
    dur = float(duration)
    gaps = [round(b - a, 3) for a, b in zip(ts, ts[1:])]
    out = {
        "n": len(ts),
        "per_min": round(len(ts) / dur * 60, 2) if dur > 0 else 0.0,
        "gaps": gaps,
        "gap_median": None,
        "gap_stdev": None,
        "gap_min": None,
        "gap_max": None,
    }
    if gaps:
        out["gap_median"] = round(st.median(gaps), 2)
        out["gap_stdev"] = round(st.pstdev(gaps), 2) if len(gaps) > 1 else 0.0
        out["gap_min"] = round(min(gaps), 2)
        out["gap_max"] = round(max(gaps), 2)
    return out


def pace_profile(cut_times, caption_times, duration):
    """比較「剪點」與「換句」兩條節奏軌，判定這支片的節奏主體是誰。

    這是整套拆解裡最有轉用價值的一個數字：換句速率高於刀速率，代表推進感
    是**文字**在扛而不是剪接在扛 —— 也就是說素材不夠、只有一顆長鏡頭時，
    不必硬切，把節奏交給字幕即可（`knowledge/vertical-teardown-method.md` §3）。

    參數皆為時間戳 list（秒）＋片長（秒）。純 Python。

    回傳 dict：
        cuts / captions   兩條軌各自的 `rhythm_stats()`
        ratio             換句每分 ÷ 剪點每分（剪點為 0 時 None）
        driver            'captions' / 'cuts' / 'unknown'
        verdict           一行 ASCII 判讀字串，可直接印

    ⚠️ 這條規則的證據等級是 PLAUSIBLE 不是 PROVEN（樣本全是成功片、沒有失敗
    對照組）。所以它在 `shorts_gate.py` 是 **warn 不是 fail** —— 這裡也一樣只
    報數字給人看，不替人決定。
    """
    cuts_s = rhythm_stats(cut_times, duration)
    caps_s = rhythm_stats(caption_times, duration)
    cpm, lpm = cuts_s["per_min"], caps_s["per_min"]

    if cpm <= 0:
        ratio, driver = None, "unknown"
        verdict = "no cuts detected -> cannot compare (single take, or lower --thresh)"
    else:
        ratio = round(lpm / cpm, 2)
        driver = "captions" if ratio > CAPTION_DRIVEN_RATIO else "cuts"
        verdict = "captions/cuts = %.2fx  ->  rhythm is %s-driven" % (
            ratio, "CAPTION" if driver == "captions" else "CUT")
    return {"cuts": cuts_s, "captions": caps_s, "ratio": ratio,
            "driver": driver, "verdict": verdict}


def ocr_status():
    """探測選配套件是否可用。回傳 (ocr_ok, s2t_ok, hint)。

    hint 是給使用者看的 `pip install ...` 字串（全裝好時為空字串）。
    只做 import 探測，不建立 OCR engine（建 engine 會載模型、很慢）。
    """
    missing = []
    try:
        import rapidocr_onnxruntime            # noqa: F401
        ocr_ok = True
    except Exception:                          # noqa: BLE001 — 缺套件或 onnx 載入失敗都算沒有
        ocr_ok = False
        missing.append(OPTIONAL_PKGS[0])
    try:
        import opencc                          # noqa: F401
        s2t_ok = True
    except Exception:                          # noqa: BLE001
        s2t_ok = False
        missing.append(OPTIONAL_PKGS[1])
    return ocr_ok, s2t_ok, ("pip install " + " ".join(missing)) if missing else ""


def _run(argv):
    return subprocess.run(argv, capture_output=True, text=True, errors="replace")


def probe(path):
    o = _run(["ffprobe", "-v", "error", "-select_streams", "v:0",
              "-show_entries", "stream=width,height,r_frame_rate",
              "-show_entries", "format=duration", "-of", "csv=p=0", path]).stdout
    vals = [x for x in o.replace("\n", ",").split(",") if x]
    w, h = int(vals[0]), int(vals[1])
    fr = vals[2]
    dur = float(vals[-1])
    num, den = (fr.split("/") + ["1"])[:2]
    return w, h, round(float(num) / float(den), 2), dur


def cuts(path, thresh=0.25):
    """剪點偵測。

    ⚠️ 不可以加 `-v error` —— showinfo 走 INFO 等級，壓掉之後會**回報 0 刀**
    而且完全不報錯（2026-07-28 踩過，一度誤判五支片全是單鏡到底）。
    """
    out = _run(["ffmpeg", "-hide_banner", "-i", path, "-vf",
                "select='gt(scene,%g)',showinfo" % thresh, "-f", "null", "-"]).stderr
    ts = [float(x.split(":")[1]) for x in out.split() if x.startswith("pts_time:")]
    return [t for t in ts if t > 0.2]


def loudness(path):
    out = _run(["ffmpeg", "-hide_banner", "-i", path, "-af", "ebur128",
                "-f", "null", "-"]).stderr
    vals = [l for l in out.splitlines() if l.strip().startswith("I:")]
    return vals[-1].split()[1] if vals else "?"


def _stats(ts, dur, label):
    iv = [round(b - a, 2) for a, b in zip(ts, ts[1:])]
    print("  %-10s %3d 次 / %5.1f 次每分" % (label, len(ts), len(ts) / dur * 60), end="")
    if iv:
        print("  中位間隔 %.2fs  標準差 %.2f  最短 %.2f" %
              (st.median(iv), st.pstdev(iv) if len(iv) > 1 else 0,
               min(iv)))
    else:
        print()
    return iv


def caption_track(path, band, dur, w, h, step=0.5, min_conf=0.75):
    """抽字幕帶 → OCR → 簡轉繁 → 去重，回 [(t, text)]。缺套件就回 None。"""
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        return None
    try:
        from opencc import OpenCC
        cc = OpenCC("s2twp").convert
    except Exception:
        def cc(x):
            return x

    top_r, hgt_r, rcut = BANDS[band]
    y, bh = int(h * top_r), int(h * hgt_r)
    cw = int(w * (1 - rcut))
    crop = "crop=%d:%d:0:%d" % (cw, bh, y)

    # 引擎模組級快取：RapidOCR() 初始化 ~2-3s，掃資料夾時每支重建=N 倍浪費
    global _ENGINE
    try:
        _ENGINE
    except NameError:
        _ENGINE = RapidOCR()
    engine = _ENGINE

    # 前置濾波：帶內畫面沒變就不跑 OCR（OCR 是整條流程最貴的一步，~1-2s/幀）。
    # 字幕換句必造成帶內像素變化，門檻取很低（灰階平均差 2.0/255）不會漏真換句；
    # 2026-07-29 實測：25 條字幕的片，濾波前後抽出的字幕逐條相同，時間 -40%+。
    import numpy as _np
    from PIL import Image as _Im

    def _band_sig(fp):
        return _np.asarray(_Im.open(fp).convert("L").resize((64, 16)), dtype=_np.int16)

    rows = []
    with tempfile.TemporaryDirectory() as td:
        _run(["ffmpeg", "-hide_banner", "-v", "error", "-i", path, "-vf",
              "%s,fps=%g" % (crop, 1 / step), os.path.join(td, "f_%04d.png")])
        prev_key = None
        prev_sig = None
        for i, fp in enumerate(sorted(glob.glob(os.path.join(td, "f_*.png")))):
            sig = _band_sig(fp)
            _th = float(os.environ.get("TEARDOWN_SKIP_THRESH", "2.0"))
            if prev_sig is not None and _np.abs(sig - prev_sig).mean() < _th:
                continue                      # 帶內沒變 → 這幀不可能有新字幕
            prev_sig = sig
            res, _ = engine(fp)
            parts = []
            for _b, t, s in (res or []):
                t = t.strip()
                # 濾掉平台 UI 噪音：純數字/純符號（讚數、留言數會滲進字幕帶）
                if float(s) < min_conf or not t:
                    continue
                if all(ch.isdigit() or ch in ".,+-%萬KkMm" for ch in t):
                    continue
                parts.append(t)
            if not parts:
                continue
            txt = cc(" ".join(parts))
            key = "".join(ch for ch in txt if ch.isalnum())
            if prev_key and _near_dup(key, prev_key):
                continue
            rows.append((round(i * step, 1), txt))
            prev_key = key
    return rows


def _near_dup(a, b, ratio=0.86):
    """近似重複判定：連續幀的 OCR 會有 1-2 字抖動，不該算成新的一句。

    ⚠️ 用 difflib（**順序敏感**）不要用「字元集合重疊率」——中文常用字
    （的/了/是/我）到處都有，集合法會把不同句子判成同一句。
    2026-07-28 第一版就是這樣寫的，一支 22 條字幕的片只抽出 9 條，
    而且**不會報錯**，看起來只是「這支字幕比較少」。
    """
    if not a or not b:
        return False
    if a == b:
        return True
    from difflib import SequenceMatcher
    return SequenceMatcher(None, a, b).ratio() >= ratio


def teardown(path, band="wide"):
    w, h, fps, dur = probe(path)
    print("=" * 62)
    print("%s   %dx%d  %gfps  %.1fs  LUFS %s" %
          (os.path.basename(path), w, h, fps, dur, loudness(path)))
    print("=" * 62)

    ct = cuts(path)
    cut_iv = _stats(ct, dur, "剪點")

    caps = caption_track(path, band, dur, w, h)
    if caps is None:
        print("  [SKIP] OCR 套件未安裝 -> pip install rapidocr-onnxruntime "
              "opencc-python-reimplemented")
        return
    cap_ts = [t for t, _x in caps]
    cap_iv = _stats(cap_ts, dur, "換句")

    if cut_iv and cap_iv:
        r = (len(cap_ts) / dur) / max(len(ct) / dur, 1e-9)
        print("  換句/剪點 = %.1fx  ->  %s" %
              (r, "節奏主體是字幕" if r > CAPTION_DRIVEN_RATIO else "節奏主體是剪點"))

    print("\n  -- 自動抽出的字幕腳本（OCR + s2twp；**需人工複核**）--")
    for t, txt in caps:
        print("  %6.1fs  %s" % (t, txt))
    print("\n  [!] 讀起來不像話的字（例：属害/墩到/代們）＝ OCR 誤認，不是對方真的那樣寫")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("target", help="影片檔或含影片的資料夾")
    ap.add_argument("--band", default="wide", choices=sorted(BANDS),
                    help="字幕帶（預設 wide：字幕會在片內移動，窄帶會靜默漏掉）")
    a = ap.parse_args()

    vids = ([a.target] if os.path.isfile(a.target)
            else sorted(glob.glob(os.path.join(a.target, "**", "*.mp4"), recursive=True)))
    if not vids:
        print("找不到 mp4：%s" % a.target)
        return 1
    for v in vids:
        teardown(v, a.band)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
