"""Split long text tables into embeds that respect Discord's limits.

Limits: an embed description holds 4096 characters, and ALL embeds of one message
together hold 6000 characters (title + description + fields + footer). Packing several
1024-character fields into one embed, or sending several 3800-character embeds in one
message, fails with "Embed size exceeds maximum size of 6000" for big roles and clans.
"""
import discord

DESC_LIMIT = 3900          # per embed description (Discord max 4096)
MESSAGE_LIMIT = 6000       # all embeds of one message together
MAX_EMBEDS = 10            # per message


def chunk_lines(header: str | None, lines: list[str], limit: int = DESC_LIMIT) -> list[str]:
    """Join lines into blocks of at most `limit` characters, repeating `header` atop each."""
    chunks: list[str] = []
    block = header or ""
    for line in lines:
        line = line[:limit - len(header or "") - 1]
        if block and len(block) + len(line) + 1 > limit:
            chunks.append(block)
            block = f"{header}\n{line}" if header else line
        else:
            block = f"{block}\n{line}" if block else line
    if block:
        chunks.append(block)
    return chunks


def table_embeds(title: str, header: str | None, lines: list[str], *, footer: str | None = None,
                 color: int = 0x8B4513) -> list[discord.Embed]:
    """One embed per chunk; title on the first, footer on the last."""
    chunks = chunk_lines(header, lines) or [header or "—"]
    embeds = []
    for i, chunk in enumerate(chunks):
        e = discord.Embed(color=color, description=chunk)
        if i == 0:
            e.title = title[:256]
        if footer and i == len(chunks) - 1:
            e.set_footer(text=footer[:2048])
        embeds.append(e)
    return embeds


def pack_messages(embeds: list[discord.Embed]) -> list[list[discord.Embed]]:
    """Group embeds into messages that stay under the per-message size and count limits."""
    messages: list[list[discord.Embed]] = []
    current: list[discord.Embed] = []
    size = 0
    for e in embeds:
        n = len(e)
        if current and (size + n > MESSAGE_LIMIT or len(current) >= MAX_EMBEDS):
            messages.append(current)
            current, size = [], 0
        current.append(e)
        size += n
    if current:
        messages.append(current)
    return messages


def fit_one_message(embeds: list[discord.Embed]) -> list[discord.Embed]:
    """For a message that must stay a single message (auto-updating panels): keep the
    embeds that fit and note how many table parts were left out."""
    packed = pack_messages(embeds)
    if len(packed) <= 1:
        return embeds
    kept = list(packed[0])
    note_len = 80
    while len(kept) > 1 and (sum(len(e) for e in kept) + note_len > MESSAGE_LIMIT
                             or len(kept[-1].description or "") + note_len > 4096):
        kept.pop()
    dropped = len(embeds) - len(kept)
    last = kept[-1]
    last.description = f"{last.description or ''}\n… {dropped} more part(s) do not fit in one message"[:4096]
    return kept


async def send_embeds(send, embeds: list[discord.Embed], **kwargs) -> None:
    """Send embeds over as many messages as needed. `send` is e.g. ctx.followup.send."""
    for group in pack_messages(embeds):
        await send(embeds=group, **kwargs)
