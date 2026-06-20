"""
smoke_rec_crud.py — 測錄影的「預覽串流 + 刪除」API + 編碼正確性。
錄一段 → list → 驗 codec(H.264/yuv420p/偶數) → 抓 video bytes(含 Range) → delete → 確認消失。

用法:
  python smoke_rec_crud.py           # 完整跑(含刪除)
  python smoke_rec_crud.py --keep    # 不刪除，保留檔案(印出 uid 供前端測試用)
"""
import asyncio, base64, json, subprocess, sys
from pathlib import Path
import cv2, httpx, websockets

VIDEO = r"C:\Users\user\Desktop\專題\test dadaset\彭志筠\P007.mp4"
KEEP = "--keep" in sys.argv


def probe(path) -> dict:
    """ffprobe 第一條視訊流的 codec/pix_fmt/尺寸。"""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=codec_name,pix_fmt,width,height",
         "-of", "default=noprint_wrappers=1", str(path)],
        capture_output=True, text=True)
    d = {}
    for line in out.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d


async def main():
    cap = cv2.VideoCapture(VIDEO); frames = []
    while len(frames) < 30:
        ok, fr = cap.read()
        if not ok: break
        ok2, buf = cv2.imencode(".jpg", fr, [cv2.IMWRITE_JPEG_QUALITY, 70])
        frames.append(base64.b64encode(buf).decode())
    cap.release()

    ws = await websockets.connect("ws://localhost:8765/ws/au", max_size=None)
    sid = json.loads(await ws.recv())["session_id"]

    async with httpx.AsyncClient() as client:
        # 錄一段
        await client.post("http://localhost:8765/api/record/start",
                          json={"event_type": "pain", "session_id": sid})
        for i in range(30):
            await ws.send(json.dumps({"type": "frame", "session_id": sid, "frame_index": i,
                          "client_ts": 0, "width": 640, "height": 480, "image_b64": frames[i]}))
            await ws.recv()
        stop = (await client.post("http://localhost:8765/api/record/stop",
                                  json={"session_id": sid})).json()
        uid = stop["recording_uid"]
        print(f"[1] 錄好一段: {uid}  duration={stop.get('duration_sec')}s")

        # list
        lst = (await client.get("http://localhost:8765/api/recordings")).json()
        print(f"[2] 清單: count={lst['count']}  含此筆: {any(r['recording_uid']==uid for r in lst['recordings'])}")

        # [3] 驗證編碼：H.264 + yuv420p + 偶數寬高（Chrome <video> 可預覽的關鍵）
        OUT = Path(__file__).resolve().parents[1] / "output"
        vpath = OUT / stop["video_path"]
        info = probe(vpath)
        codec, pix = info.get("codec_name"), info.get("pix_fmt")
        pw, ph = int(info.get("width", 0)), int(info.get("height", 0))
        codec_ok = (codec == "h264" and pix == "yuv420p" and pw % 2 == 0 and ph % 2 == 0)
        print(f"[3] 編碼: codec={codec} pix={pix} {pw}x{ph}  → "
              f"{'H.264 可在 Chrome 預覽 ✓' if codec_ok else 'NOT Chrome-playable ✗'}")

        # 抓 video（完整）
        vr = await client.get(f"http://localhost:8765/api/recordings/{uid}/video")
        print(f"[4] 影片串流: HTTP {vr.status_code}  Content-Type={vr.headers.get('content-type')}  "
              f"大小={len(vr.content)//1024}KB  accept-ranges={vr.headers.get('accept-ranges')}")

        # 抓 video（Range，測拖曳支援）
        vr2 = await client.get(f"http://localhost:8765/api/recordings/{uid}/video",
                               headers={"Range": "bytes=0-1023"})
        print(f"[5] Range 請求: HTTP {vr2.status_code} (206=支援拖曳)  "
              f"Content-Range={vr2.headers.get('content-range')}  收到={len(vr2.content)}B")

        if KEEP:
            await ws.close()
            print(f"\n[--keep] 保留檔案，未刪除。uid={uid}  path={vpath}")
            print("結果:", "編碼正確 ✓（可拿此 uid 跑前端 <video> 測試）" if codec_ok else "編碼有問題 ✗")
            return

        # delete
        dl = (await client.delete(f"http://localhost:8765/api/recordings/{uid}")).json()
        print(f"[6] 刪除: {dl}")

        # 確認消失
        lst2 = (await client.get("http://localhost:8765/api/recordings")).json()
        gone = not any(r['recording_uid'] == uid for r in lst2['recordings'])
        vr3 = await client.get(f"http://localhost:8765/api/recordings/{uid}/video")
        print(f"[7] 刪除後: 清單已移除={gone}  影片端點={vr3.status_code}(404=已無)")
        print(f"[8] 實體檔案還在嗎: {vpath.is_file()} (False=已刪除)")

    await ws.close()
    all_ok = codec_ok and gone and vr3.status_code == 404 and not vpath.is_file()
    print("\n結果:", "全部通過 ✓" if all_ok else "有問題 ✗")


asyncio.run(main())
