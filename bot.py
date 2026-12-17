"""Asankar archive reader bot.
Forward ZIP / RAR files to the bot (private chat, or a group where it is admin).
It lists every file inside without downloading the whole archive, and replies with the list.
ZIP members can be pulled out with /get <n> <path>.
Env: BOT_TOKEN, API_ID, API_HASH, INDEX_KEY (secret path for the HTTP index), PORT.
"""
import asyncio, json, os, struct, zlib, io, collections
from aiohttp import web
from telethon import TelegramClient, events
from telethon.tl.types import DocumentAttributeFilename
import archidx, traceback, time

LOG = collections.deque(maxlen=300)
def log(*a):
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    LOG.append(line); print(line, flush=True)

CHUNK = 512 * 1024
DATA = "/tmp/idx"; os.makedirs(DATA, exist_ok=True)
bot = TelegramClient("/tmp/bot", int(os.environ["API_ID"]), os.environ["API_HASH"])
OWNERS = {int(x) for x in os.environ.get("OWNER_IDS", "281384196").split(",")}
ARCH = {}  # n -> (chat_id, msg_id, name, kind, entries)


def fname(doc):
    for a in doc.attributes:
        if isinstance(a, DocumentAttributeFilename):
            return a.file_name
    return "file"


def reader(msg, stats=None):
    cache = collections.OrderedDict()
    async def chunk(i):
        if i in cache:
            cache.move_to_end(i); return cache[i]
        buf = bytearray()
        async for part in bot.iter_download(msg.media, offset=i * CHUNK, request_size=CHUNK, limit=1):
            buf += part
        if stats is not None: stats["chunks"] = stats.get("chunks", 0) + 1
        cache[i] = bytes(buf)
        if len(cache) > 64: cache.popitem(last=False)
        return cache[i]
    async def read(start, length):
        if length <= 0: return b""
        out = bytearray(); pos = start; end = start + length
        while pos < end:
            c = await chunk(pos // CHUNK)
            o = pos % CHUNK
            if o >= len(c): break
            piece = c[o:o + (end - pos)]
            out += piece; pos += len(piece)
        return bytes(out)
    return read


def summary(name, entries):
    files = [e for e in entries if not e.get("dir") and not e["name"].endswith("/")]
    ext = collections.Counter(os.path.splitext(e["name"])[1].lower() or "(none)" for e in files)
    top = collections.Counter("/".join(e["name"].split("/")[:2]) for e in files)
    s = [f"{name}: {len(files)} files, {sum(e['size'] for e in files)/1e6:.1f} MB"]
    s.append("Types: " + ", ".join(f"{k} {v}" for k, v in ext.most_common(15)))
    s.append("Folders: " + ", ".join(f"{k} ({v})" for k, v in top.most_common(10)))
    return "\n".join(s)


@bot.on(events.NewMessage(func=lambda e: e.message.document is not None and e.sender_id in OWNERS))
async def on_file(ev):
    m = ev.message; name = fname(m.document); size = m.document.size
    log("file", name, size, "from", ev.sender_id, "chat", ev.chat_id)
    status = await ev.reply(f"Got {name} ({size/1e6:.0f} MB). Reading the list of files inside...")
    stats = {}; read = reader(m, stats); t0 = time.time()
    async def progress(count):
        try: await status.edit(f"Reading {name}... {count} files found so far ({int(time.time()-t0)} s)")
        except Exception: pass
    try:
        entries, kind = await archidx.list_zip(read, size), "zip"
        if entries is None:
            entries, kind = await archidx.list_rar5(read, size, progress), "rar"
    except Exception as e:
        log("ERROR", name, traceback.format_exc())
        await ev.reply(f"Could not read {name}: {type(e).__name__}: {e}"); return
    log("done", name, kind, len(entries or []), "entries", stats.get("chunks"), "chunks", int(time.time()-t0), "s")
    if entries is None:
        await ev.reply(f"{name}: not a ZIP or RAR5 file (or a middle part without a table of contents)."); return
    n = len(ARCH) + 1
    ARCH[n] = (ev.chat_id, m.id, name, kind, entries)
    json.dump({"n": n, "chat": ev.chat_id, "msg": m.id, "name": name, "kind": kind, "entries": entries},
              open(f"{DATA}/{n}.json", "w"), ensure_ascii=False)
    listing = "\n".join(f"{e['size']:>12}  {e['name']}" for e in entries)
    await ev.reply(f"#{n} " + summary(name, entries))
    await bot.send_file(ev.chat_id, io.BytesIO(listing.encode()), reply_to=m.id,
                        attributes=[DocumentAttributeFilename(f"list_{n}.txt")])


@bot.on(events.NewMessage(pattern=r"^/get (\d+) (.+)$", func=lambda e: e.sender_id in OWNERS))
async def on_get(ev):
    n, path = int(ev.pattern_match.group(1)), ev.pattern_match.group(2).strip()
    if n not in ARCH: await ev.reply("Unknown archive number."); return
    chat, mid, name, kind, entries = ARCH[n]
    if kind != "zip": await ev.reply("Pulling files out works for ZIP only for now."); return
    m = await bot.get_messages(chat, ids=mid); read = reader(m)
    hits = [e for e in entries if e["name"] == path or e["name"].startswith(path.rstrip("/") + "/")]
    hits = [e for e in hits if not e["name"].endswith("/")][:50]
    for e in hits:
        h = await read(e["offset"], 30); nl, xl = struct.unpack("<HH", h[26:30])
        data = await read(e["offset"] + 30 + nl + xl, e["csize"])
        if e["method"] == 8: data = zlib.decompress(data, -15)
        f = io.BytesIO(data)
        await bot.send_file(ev.chat_id, f, attributes=[DocumentAttributeFilename(os.path.basename(e["name"]))])
    if not hits: await ev.reply("Nothing matched that path.")


@bot.on(events.NewMessage(func=lambda e: e.message.document is not None and e.sender_id not in OWNERS))
async def on_stranger(ev):
    log("file from non-owner", ev.sender_id)
    await ev.reply(f"This bot is private. Your Telegram id: {ev.sender_id}")


@bot.on(events.NewMessage(pattern=r"^/(start|help)"))
async def on_help(ev):
    log("start from", ev.sender_id)
    await ev.reply(f"Your id: {ev.sender_id}\n" + "Forward a ZIP or RAR file to me and I'll list everything inside it.\n/get <number> <path> pulls a file or folder out of a ZIP.")


async def http():
    app = web.Application(); key = os.environ.get("INDEX_KEY", "x")
    async def ok(r): return web.Response(text="ok")
    async def idx(r):
        if r.match_info["k"] != key: raise web.HTTPNotFound()
        return web.json_response([json.load(open(f"{DATA}/{f}")) for f in sorted(os.listdir(DATA))])
    async def logs(r):
        if r.match_info["k"] != key: raise web.HTTPNotFound()
        return web.Response(text="\n".join(LOG))
    app.router.add_get("/", ok); app.router.add_get("/index/{k}", idx); app.router.add_get("/log/{k}", logs)
    rn = web.AppRunner(app); await rn.setup()
    await web.TCPSite(rn, "0.0.0.0", int(os.environ.get("PORT", 10000))).start()


LAST = [0.0]
@bot.on(events.NewMessage())
async def _touch(ev):
    LAST[0] = time.time()
    log("msg from", ev.sender_id, "chat", ev.chat_id, "doc" if ev.message.document else "text", (ev.raw_text or "")[:40])


async def keepalive():
    # Render free sleeps after 15 min with no web traffic; stay awake for 90 min after the last message.
    import time, aiohttp
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if not url: return
    LAST[0] = time.time()
    async with aiohttp.ClientSession() as s:
        while True:
            await asyncio.sleep(600)
            if time.time() - LAST[0] < 5400:
                try: await s.get(url, timeout=aiohttp.ClientTimeout(total=20))
                except Exception: pass


async def main():
    await http()
    asyncio.create_task(keepalive())
    await bot.start(bot_token=os.environ["BOT_TOKEN"])
    log("bot started")
    await bot.run_until_disconnected()

asyncio.run(main())
