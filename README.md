# gifsaz-bot

Free and open-source text-on-GIF writer.

Telegram GIF editor bot (@gifsazxbot): send a GIF plus text, pick font
and size (25% / 40% / 50% / 60% / 75%) with the inline buttons, tap Confirm, and the
captioned GIF comes back as a normal inline GIF.

## Run on Railway

1. New Project -> Deploy from GitHub repo -> this repo. Railway builds
   the `Dockerfile` (Python + ffmpeg; the Vazirmatn Bold font is fetched
   at build time).
2. In the service's Variables, add `BOT_TOKEN` with the token from
   @BotFather. Never commit the token to this repo.
3. Optional but recommended: add a Volume mounted at `/data` and set
   `STATE_PATH=/data/state.json` so sessions and the update offset
   survive redeploys.
4. Deploy. A healthy start logs `running as @gifsazxbot`.

Only one instance may poll Telegram at a time; stop any other copy of
the bot before this one starts.

## Fonts

`FONTS` in `bot.py` maps font id -> (button label, font file). The
bundled file is Vazirmatn Bold (SIL OFL, see `fonts/OFL.txt`), standing
in for IRANSans. Add entries there for more fonts.
