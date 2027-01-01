# EPUB to audiobook with ElevenLabs

Turn an EPUB into one MP3 per chapter. It is one Python file with no dependencies.

You see the chapters and the character count first. Nothing is sent to ElevenLabs until you add `--make` and type `yes`.

## Use it

You need Python 3.9 or newer.

```bash
curl -O https://raw.githubusercontent.com/aivoicedb/epub-to-audiobook-elevenlabs/main/epub2audiobook.py
python epub2audiobook.py book.epub
```

In PowerShell, use `curl.exe` instead of `curl`.

```text
Alice's Adventures in Wonderland

   1  The Project Gutenberg eBook of Alice's Adventures        851 characters  about 1 min
   2  Alice’s Adventures in Wonderland                          86 characters  about 1 min
   3  Contents                                                 437 characters  about 1 min
   4  CHAPTER I. Down the Rabbit-Hole                       11,339 characters  about 14 min
   ...
```

Make one chapter first and listen to it:

```bash
export ELEVENLABS_API_KEY=your_key
python epub2audiobook.py book.epub --chapters 4 --make
```

In PowerShell, set the key with `$env:ELEVENLABS_API_KEY = "your_key"`.

Then make the rest. Finished parts are kept, so you don't pay for them again:

```bash
python epub2audiobook.py book.epub --chapters 4- --make
```

The MP3s and a playlist go into a folder named after the book. If it stops, run the same command again to continue.

## Options

| Option | What it does |
| --- | --- |
| `--make` | Create the audio. Without it, you only see the plan |
| `--chapters 1-3,7` | Only these chapters. `4-` means chapter 4 to the end |
| `--voice jake` | A name from the table below, or any ElevenLabs voice ID |
| `--model eleven_flash_v2_5` | Use another model. The default is `eleven_v4`. `--help` lists them all |
| `--out folder` | Choose the output folder |
| `--yes` | Don't ask before spending credits |

## Voices

| Name | Good for | Listen |
| --- | --- | --- |
| `colby` (default, 2x credits) | Warm Southern storytelling, memoir and history | [Colby](https://aivoicedb.com/voices/colby) |
| `marcus` (2x credits) | Business, self-help and other brisk nonfiction | [Marcus](https://aivoicedb.com/voices/marcus) |
| `don` | Long audiobooks and documentaries | [Don](https://aivoicedb.com/voices/don) |
| `summer` | Sleep stories and meditation | [Summer](https://aivoicedb.com/voices/summer) |
| `jake` | True crime, mystery and thrillers | [Jake](https://aivoicedb.com/voices/jake) |
| `dean` | Horror and noir | [Dean](https://aivoicedb.com/voices/dean) |

Colby and Marcus use 2x credits, though that can vary by plan. For a long book at the standard rate, use `--voice don`.

These are ElevenLabs Voice Library voices, so they need a paid ElevenLabs plan over the API. A Free key gets a 402 error. To use a voice from your own account, pass its ID to `--voice`.

Avoid ElevenLabs Default voices such as George and Sarah. They expire on December 31, 2026.

## Good to know

- Only use books you have the right to record, such as your own or ones in the public domain where you live. Copy-protected EPUBs are refused.
- Long chapters are sent in parts of up to 5,000 characters. ElevenLabs' request stitching keeps the voice steady between parts, except on `eleven_v3`, which doesn't support it.
- Footnote numbers are left out when the book marks them as footnotes. Text inside images is not read.
- The minutes are estimates. To plan a budget, see [what an audiobook costs to narrate](https://aivoicedb.com/cost/audiobook).
- Listen before you publish. See [how to choose an audiobook voice](https://aivoicedb.com/guides/best-ai-voices-for-audiobooks). AI voices can misread names and numbers. Many stores also ask you to say that the narration is AI.

## Who makes this

[AIVoiceDB](https://aivoicedb.com) is independent and not affiliated with ElevenLabs. We promote the six voices above and may earn rewards when you use them. Colby and Marcus earn us more.

Claude Code helped write this tool. The tests use a fake ElevenLabs server, so they cost nothing: `python -m unittest discover -s tests`. We have not run it against the real API yet, so start with one short chapter and tell us if something is off.

MIT license.
