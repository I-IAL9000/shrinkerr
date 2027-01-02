# Changelog

All notable changes to Shrinkerr are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Upgrade notes
- **Set up sign-in after updating.** Shrinkerr now requires it: unless password login was already on, it asks how people sign in (a username and password, or your reverse proxy's) before anything else. Download clients, Sonarr / Radarr and remote workers keep using the API key.
- **The API key only works in the `X-Api-Key` header**, no longer in a URL (`?api_key=`). Switch scripts and dashboard widgets that put it in the URL; Prometheus can send it as a bearer token and webhooks as the Basic-auth password.
- **Your settings stay as they were.** The new defaults (keep originals 7 days, reject encodes below VMAF 88, leave subtitles alone until languages are chosen, skip hardlinked files, content type detection) are for new installs; turn them on in Settings if you want them.
- **Files scanned before 0.10 get their new details in the background**: width, aspect ratio, frame rate, 10-bit, interlaced and HDR are read a couple of files at a time after the update (opening a file reads it straight away), so the Picture and HDR filters fill in over several hours on a big library. The first full scan still takes longer: it reads every file once more, for the hardlink details too.
- **Update remote workers to 0.10 as well**: older workers don't know the new per-job settings (a rule's originals policy, Fix for direct play, before / after frames, Dolby Vision).
- **Download the NZBGet / SABnzbd script again** if you use one (Settings → Integrations): a downloaded script never sent the API key built into it, so with your key set in NZBGet too every download was refused and left unconverted (SABnzbd: always); the old script also skips every download whose Sonarr / Radarr tag check is turned off.
- **Dolby Vision profile 7 and 8 files can now be converted** (keeping their Dolby Vision) when HEVC is among the codecs you convert from; before, they were never converted.

### Added
- **Language changes reach the files already scanned**, in the background, with no rescan, and pending jobs follow. Tracks you keep or remove by hand stay as you set them ("your choice") through language changes, rescans and language detection.
- **Pending jobs show what they'll do**: click one for its video quality, every audio and subtitle track and whether it goes, the languages it detects (tracks marked und), the expected saving and what becomes of the original — and change its tracks right there. A summary above the list covers the whole pending queue.
- **Audio and subtitle options**: a stereo compatibility track (AAC, EAC3 or AC3, optionally loudness-normalised) beside surround or DTS / TrueHD audio, "Also convert lossy DTS", Atmos and DTS:X kept lossless, and image subtitles (PGS, VobSub, DVB) read with OCR into SRT tracks.
- **Direct play**: Scanner filters find what makes Plex, Jellyfin and Emby transcode (Hi10P, WebVTT subtitles, image-only subtitles, no compatible audio in the main language, old containers), and **Fix for direct play** in Add to Queue converts or remuxes what needs it, each fix (remux old containers, convert Hi10P, WebVTT into SRT, SRT copies of image subtitles, a stereo compatibility track) ticked or not.
- **Scanner filters combine and count**: pills in a group match any of them, groups must all match, Alt-click excludes a pill, every pill shows how many files it would give, and the filter is part of the page address. Advanced Search uses the same filters, with no 5,000-file limit.
- **Many new Scanner filters**: big for its resolution (a bitrate over what's usual at the file's resolution: 12 Mbps for HEVC / AV1, 20 for H.264 and older at 1080p, less below), more codecs and containers, Atmos / 7.1 / commentary, image / external / forced / SDH subtitles, HDR (Dolby Vision, HDR10, HLG), 10-bit / Hi10P / interlaced / variable frame rate, below Sonarr / Radarr's cutoff or unmonitored, missing my language, health, past outcomes, recently added, extras, hardlinked (seeding), Maintainerr's "Leaving soon", and not watched in 6 months / 1 year / 2 years. Advanced Search adds release group, frame rate, bit depth, year, rating, genre, TV network and show status; a **Savings** sort puts the biggest wins first.
- **Saved views**: save the Scanner's filter as a view, open it from the sidebar, match it in a rule, or limit auto-queue to it.
- **A file's technical details** in the Scanner — duration, codec with bit depth and HDR, bitrates, size, aspect ratio, frame rate, container, each audio track's profile and bitrate — HDR badges, and an IMDb link for every matched title.
- **HDR and Dolby Vision**: HDR10 and HLG stay HDR, and Dolby Vision profiles 7 and 8 keep their Dolby Vision (dovi_tool, in both images; profile 7 becomes 8.1). Profile 5, resized or AV1 encodes, Quick Sync / VAAPI and discs keep a Dolby Vision file's video as it is: the job still does its other work (track clean-up, Fix for direct play) and says why. Settings → Video → **Dolby Vision** can drop it instead and convert the HDR10 under it, when it can't be kept or always.
- **Remove Dolby Vision without re-encoding**: with Settings → Video → Dolby Vision on "Convert to HDR10", a clean-up removes a profile 7 or 8 file's Dolby Vision and copies the HDR10 and HDR10+ under it as they are (for players that won't play Dolby Vision with HDR10+). Filter the Scanner to Dolby Vision and Add to Queue with Cleanup only: "What will happen" counts the files it's removed from, and says why the others keep it.
- **VMAF target quality**: each title gets its own quality — samples are encoded and scored, and the file is encoded at the lowest quality that still reaches your target score (95 by default, which looks the same as the original). The setup wizard recommends it as **Automatic**. And **before / after frames** of every conversion, compared with a slider.
- **VMAF target per rule, and a search that holds it**: a rule can set its own VMAF target or switch it off (its files keep the rule's quality), a file that misses the target by more than a point is encoded once more, a queued job keeps the target it was queued with, and Add to Queue says which files search for which target and how long each search takes.
- **A VMAF target a file can't reach** (grainy footage levels off below it) settles where the score stops improving instead of at the best quality, and a file whose samples come out larger than the original's keeps its video, without the full encode.
- **VMAF target per batch**: Add to Queue chooses the target for what it queues — Settings' (or a rule's), Off to encode at the quality chosen there, or a score of its own — and Edit settings in the Queue changes it for jobs already waiting.
- **Add to Queue says what "Auto" means**: Encoder, Preset, Audio and Resolution name what they come to — Settings' value and the ones rules give instead ("Settings: P3 · Rule: P4"). The VMAF target sits above the quality it decides, the preset beside the quality, and the quality can't be moved while the target finds every file's.
- **Adding a waiting file again updates its job**: Add to Queue skipped a file already waiting in the queue, and the settings chosen were dropped; its job now takes them, in its place in the queue (a job already converting is left as it is).
- **Edit pending jobs' settings**: **Edit settings** in the Queue's selection bar, or the pencil on a pending job, opens Add to Queue's settings for them (encoder and quality, Force re-encode, your rules, the VMAF target and the rest); the jobs take them where they wait, so a clean-up can become a conversion, and each keeps its priority unless you pick one. It starts from what the jobs were given there or in an earlier edit (not their rules' settings), names the settings selected jobs differ in, and the rows show the change at once. It replaces the selection bar's Video preset, Audio preset and VMAF target menus.
- **Keep lossless audio for one batch**: Add to Queue chooses what its conversions do with lossless audio — Settings', **Keep lossless** or **Convert** to Settings' codec — and a waiting job says which tracks it converts and which it keeps. "Copy (passthrough)" only ever set the other tracks' codec, so there was no way to keep TrueHD with Settings converting it.
- **VMAF target on discs**: Blu-ray and DVD folders and ISOs get their own quality too, from samples cut out of the main title; a file the target couldn't test says so in its details.
- **AV1 per rule**: a rule's output codec can be AV1 (SVT-AV1 on the CPU, NVENC on an RTX 40 or later, Quick Sync on Intel Arc); HEVC stays the default.
- **Review before replace**: converted files wait in Queue → Review, the original untouched, until you approve or reject them; a file Sonarr / Radarr replaced meanwhile isn't overwritten.
- **Hardlink-aware**: files a torrent client still seeds are left out of the queue — converting them uses more space, not less. On for new installs.
- **Savings estimates learn from your conversions**: per CQ, and by bitrate (bits per pixel), source (remux, Blu-ray, WEB-DL, HDTV, DVD) and codec, from all of them, including remuxes whose audio was re-encoded. On one library of 84K conversions this cut the typical error from 12% to 10% (remuxes: 26% to 6%), and the queue's total from 10% too high to 3% too low. The Scanner's savings card adds up each file's estimate.
- **Rules do more**: a rule can set the audio languages, a subtitle policy, what happens to originals, its own minimum VMAF, a minimum saving and AV1, and match content type, a saved view or Plex / Jellyfin watched status. Rules export and import as YAML, a rule library has ready-made ones, and "Test a file" shows which rule applies and why.
- **Policies**: run a saved view on a schedule within a budget ("up to 200 GB each night"), and **Free space…** picks the conversions that free N GB fastest.
- **More integrations**: a Sonarr / Radarr Connect webhook for torrent setups, Bazarr told about rewritten files, a wait after an import so Bazarr's subtitles are merged in, Maintainerr's leaving-soon titles kept out of the queue, and corrupt files replaced through Sonarr / Radarr after a dry run.
- **Notifications by ntfy, Gotify and Apprise** (100+ services), with new events: a VMAF rejection, a remote worker going offline and a weekly summary.
- **Prometheus metrics, a Homepage / Homarr widget and Home Assistant over MQTT**, with sensors and a switch that starts and pauses the queue.
- **Doctor**: one page that checks the setup and makes a diagnostics file for bug reports, with secrets taken out. And a copy-ready remote worker command on the Nodes page.
- **Demo mode** for a public, read-only demo, a guide for coming from Tdarr or Unmanic, and new documentation: what happens to your files, hardware, Unraid / TrueNAS / Synology, a comparison, how Shrinkerr is built, CONTRIBUTING and SECURITY.
- **Docker images can run as your own user** (`PUID` / `PGID` / `UMASK`) and carry OCI labels; each release also gets minor-line tags (`:0.10`, `:0.10-nvenc`) for patches only.
- **Add to queue from an open file** in the Scanner: next to Request replacement and Search for upgrade, with the same estimate as the toolbar, and without ticking the file or changing what's selected.
- **Fix for direct play when converting** (Settings → Video, off by default): ticks Fix for direct play in Add to Queue, and every conversion queued another way also adds SRT copies of image subtitles and a stereo compatibility track where a file needs them.
- **Search for subtitles with Bazarr** from an open file in the Scanner, when Bazarr is set up: Bazarr searches in the background for the subtitles the movie or series is missing, and a message says it started, or why it couldn't.

### Changed
- **Ignored files still get their clean-up**: an ignored file (by hand, its folder or a skip rule) is never converted, but its audio and subtitle clean-up runs — from Add to Queue and from auto-queue, new files in ignored folders too — as with an "ignore" rule. Add to Queue's **Override rules**, now off to start with, converts them anyway.
- **Scanner counts are instant**: which files each filter matches is kept up to date as your library changes, so a click updates every count at once instead of re-reading the library (12 seconds on a big one). It's built once in the background after the update, and kept in the data folder.
- **A simpler filter bar**: All (with the number of files in the Scanner), four quick filters (Needs conversion, Audio cleanup, Subtitle cleanup, New) and a menu per topic — Status, Video, Audio, Subtitles, Language, Library, Watched, Direct play — instead of 90 pills. Options with no files are greyed out, the active filters show as chips with Clear all, and within a section ticking several options shows files matching any of them (Queue, Health, Language, Added and File options used to narrow each other). Video adds bitrate tiers with their numbers (under 3, 3–15, over 15 Mbps) and Watched the Plex watchlist. Lists with counts: audio and subtitle language, audio codec and channels (7.1+ replaces the 7.1 option), subtitle format (SRT, ASS, PGS, VobSub…, in the file or beside it), a Title menu (genre, year, rating, country, network, show status), and under Library the media folders and a folder search.
- **Sign-in is required**, as in Sonarr v4: a username and password on Shrinkerr's page (for everyone, or not from local addresses), or **External** when a reverse proxy signs people in. API keys keep working.
- **Safer defaults for new installs**: originals kept 7 days, encodes below VMAF 88 rejected, subtitles left alone until you choose languages, hardlinked files skipped, content type detection on — and one clear choice for originals: kept N days, trashed or deleted.
- **Settings has a page per topic**, a search box, and one Save bar that sends only your changes and warns before you leave unsaved; the theme can follow your system.
- **A new setup wizard**, one step at a time, previewing your language choices on your own files; reopen it at `/?setup`.
- **One set of quality presets** — Max quality, Quality, Balanced, Max savings and Smallest — for every encoder, in the wizard and Settings → Video.
- **Content type and resolution set the job's quality** (they only changed the estimate before), with an editable table per content type; anime, animation, grain and remuxes get slightly more quality than everyday content.
- **Add to Queue shows what will happen** — the encoder that will run, what becomes of the originals, the tracks removed — and **Add & start** queues and starts in one go.
- **Update notices follow your channel** (`:develop` builds hear about develop builds), show it, and can be turned off.
- **Re-measure suspect VMAF scores is gone**: it needed each job's original, which is rarely kept after a conversion, and counted ordinary scores under 93 as suspect.
- **The VMAF check scores the whole film, not one scene**: a converted file is scored in the 3 to 6 windows the VMAF target samples, not one 30-second window a third of the way in, which scored one film 98.4 where the sample points said 92.9 — it suggested room the encode didn't have. A disc keeps its one window.
- **The VMAF target search is faster**: each round aims where the scores so far cross the target, instead of steps of 2, 4, 8 and halving — about a third fewer rounds for the same answer (Sgt. Bilko: 3 instead of 6), and a half step its neighbours already rule out isn't scored. A round takes about half the time: samples are scored on every CPU thread and every other frame, while the next one encodes. A film starts where recent searches landed instead of at its rule's quality.
- **Settings explain themselves in a line**: each setting says what it does in one line, the full explanation opens in place under **More**, and Settings search still finds it (and opens it).
- **The quality (CQ) help no longer says 25 and up loses quality**: which CQ looks like the original depends on the source — a clean remux often holds up at 28–32, grain and web releases need 20–24 — as the VMAF target finds. The encoding guide's table says so too.
- **Advanced Search's language conditions list every language in your library**, by name, as the Scanner's Language menu does: audio offered 26 (no Icelandic) and subtitles none. They find a language by any of its codes (French is fre, fra or fr).
- **The Library menu cuts a folder's path at the start** (…/TV1/Kraftaverk), so the folder's own name shows.
- **Placeholder text is a cool grey in the dark theme**, a little dimmer than other grey text, instead of the browser's neutral grey.
- **The Scanner remembers its sort** when you come back to it, as it does its filters (it went back to A–Z).
- **The Scanner opens in the poster view**; the folder tree is a click away, and a view you picked stays as it was.
- **The Scanner's selection bar fits on one line**: Add to Queue, Rescan, Ignore and ⋯ for the rest (detect languages, rename, health checks, Sonarr / Radarr, remove, trash files). Refresh Posters is gone (posters are fetched after every scan, every few hours, and as the poster view shows titles), and the filter pills' counts sit on a faint badge.
- **The Queue's selection bar looks like the Scanner's**: pill buttons of one height, with icons, and Edit settings as the main action. Select all and Deselect all are buttons, not links, and Ignore and Remove are no longer red.
- The Queue's four move arrows are one segmented pill.
- **Add to Queue stays where you are while it re-estimates**: each change to its encoding settings put a spinner in place of the whole dialog, which shrank and came back scrolled to the top; the numbers now dim until the new estimate is in, and Cancel / Add to Queue stay in view under the scrolling settings.
- **Files that came out larger aren't ignored**: they're marked **Came out larger** in the Scanner (when, and at what quality), new downloads and policies still leave them alone, and Add to Queue converts them again — with another quality, no override needed. Files you ignore stay ignored.
- **A calmer look**: one figure per page in the accent (no more purple, green, orange and red numbers everywhere), share bars instead of the Dashboard's donuts (and one VMAF card, not two with the same counts), Monitor's gauges as full-width bars, one per line, with softer figures and no row repeating its cards, sizes, fps and ETAs in a monospace font, and a finished job's sizes as before → after.
- Schedule no longer has Quick Actions; the queue starts and pauses from the Queue page.
- A rule with its own VMAF target has no CQ to set: the target finds each file's quality, and a file it can't test gets Settings' quality.

### Security
- The API key works only in the `X-Api-Key` header, not in URLs, where it ended up in logs and browser history; live updates use one-time tickets.
- **The outbound-URL check refuses cloud metadata addresses over IPv6 too** (AWS, Google Cloud), and the Telegram bot token is masked in settings like the other notification secrets.
- Demo mode never hands out the API key, backups or download scripts; links in the in-app changelog only open http(s) addresses; scan progress and cancel files live in the data folder instead of fixed names in `/tmp`.

### Fixed
- **SRT copies of a multi-language .idx/.sub reach the file**: a clean-up failed (ffmpeg exit 234, "Stream map matches no streams"), and a conversion finished without them.
- **Plex's trash is emptied between scans, not during them**: "Empty trash after scan" could empty it while Plex was scanning, and the two could block each other until Plex was restarted. It waits for the scans to end now, and empties a library's trash once for all the conversions waiting.
- **A media folder moved to another share is followed**: once the new folder is added in Settings, the watcher moves its files there with your changes and their jobs, and queues again the jobs that failed because the file was gone. It kept the old folder's files listed and never looked in the new one.
- **Discs get their direct-play fixes**: a converted Blu-ray or DVD (folder or ISO) now gets its image subtitles as SRT and its stereo track; Add to Queue offered both and the conversion left them out.
- **Estimates no longer promise 95% for large files**: they scale the size of the output, not the savings, so remuxes learned at one CQ aren't estimated far too high at another. They learn from conversions with a VMAF target too: one with a target is estimated by what those saved, not by the job's CQ.
- **Add to Queue converts files whose conversion was discarded**: one that came out larger, missed the minimum VMAF or couldn't keep its HDR marked the file converted, so adding it again never converted it. Files marked that way are put right once, at start-up.
- **A file the Scanner was wrong about still gets its track clean-up**: when it's converted already, the job corrects the Scanner (as in 0.9.165) and then does the clean-up.
- **Policies and Free space… leave out files whose conversion was discarded**: a policy could choose the same ones every night and queue nothing.
- **Remote workers clean up when the conversion isn't used**: when the converted file came out larger, or couldn't keep the HDR, a worker left out the track removal too, and the server never noted "came out larger" or offered Keep anyway.
- **A track clean-up on a remote worker no longer marks the file as converted**: a file still to convert was then never converted.
- **Keep anyway works after a track clean-up**: it took the cleaned-up original for another release and deleted the larger file it was holding.
- **A download processed twice leaves its kept original alone**: the NZBGet / SABnzbd scripts also sent the files in `.shrinkerr_backup` and `.shrinkerr-review`, and they were converted too.
- **The original language is the default track after it's moved first**: the old first track kept its default flag, so players went on starting with it.
- **Remote workers follow Settings for jobs without a rule**: the CPU preset and CRF, NVENC's when a rule picked it, the audio codec and bitrate, the resolution and AV1 (they used built-in defaults), and the original language goes first there too.
- **Undoing a job whose conversion came out larger** also deletes the larger file held for Keep anyway; it stayed in `.shrinkerr-review` for good.
- **"Queue Complete" waits for the last job**: with several jobs at once it was sent while others were still running, and again after each.
- **`GET /api/webhooks/status`** always answered with an error 500.
- **Downloads from the NZBGet / SABnzbd scripts skip "Wait after an import"**: they aren't imported yet, so the wait only held the download client up.
- **Activity no longer lists "[backfill] sentinel"**, an internal note, as an event, and events made from older jobs lose their "[backfill]" prefix.
- **The demo's folders look like real ones**: its Doctor said they weren't found, and the Dashboard showed 0 B free.
- **Rules keep working when Plex, Jellyfin or Emby is down during a sync**: the sync, every 3 hours, deleted the saved labels, collections, genres, tags and watched statuses and stored nothing, so a rule on one ("ignore" included) stopped matching until the next sync that worked. What can't be read stays as it was, and Sync from Plex says when Plex can't be reached.
- **A label on a movie file that shares its folder with other movies is only that movie's**: loose in the library's folder, or in one such as Movies/Action, its label, collection, genre, tag, watched status, last play and Maintainerr collection counted for every movie there.
- **Rules work with Plex, Jellyfin and Emby on Windows**: with a path mapping to a Windows folder (`/media/Movies=D:\Films`), a Plex rule (label, collection, genre, library or watched status) matched nothing, and a Jellyfin or Emby one on a movie's tag, genre or watched status could match the whole library. Plex on Windows is also asked to scan a converted file's folder when the mapping is for a folder above its libraries (`/media=D:\Media`).
- **Sonarr and Radarr on Windows work**: with a path mapping to a Windows folder (`/media/TV=D:\TV`), a file's series or movie is found after a conversion, for a rule's Sonarr / Radarr tag, and for Replace and Upgrade (0.9.164 only stopped the freeze). Files they import are also queued now, and the Below cutoff and Unmonitored filters list their files.
- **Several path mappings work the same for Plex, Jellyfin and Emby**: separate them with `;`. Jellyfin and Emby ignored every mapping written that way, and nothing said they wanted a comma; commas still work. A mapping also no longer takes in a folder whose name only starts the same (`/films` and `/films 4K`).
- **Unticking titles after Select all works for every title**: from the second one on, a title in another media folder stayed ticked while others lost their ticks; and Ignore, Rename, Upgrade and Replace could then take every file in that media folder, the ones outside your filter included. They take exactly the ticked files now.
- **A folder ignored inside another ignored folder no longer frees the rest**: with a show and its Season 1 both ignored, the show's other seasons counted as not ignored and could be converted; the same with skip rules on a folder and one inside it. The dashboard's count of what's left to convert follows the Scanner's ignores exactly now, exempt files included.
- **Request replacements, Search for upgrades and Rename keep to your filter**: for a title ticked by hand they took every file in it, the ones outside the filter included, and Request replacements asked about "1 file". The number it asks about is the files it will replace. Ignore still takes the whole title.
- **Jellyfin and Emby rules match the title, not its whole library**: a tag or genre rule that matched one show applied to the whole TV library, as did one matching a movie kept as a DVD or Blu-ray folder (a watched rule and the "Not watched in" filters, too). Without Plex set up, titles that lose a genre leave its rule at the next sync.
- **HDR video is always encoded in 10-bit**: with Bit Depth on "Match source" or 8-bit, an 8-bit HDR10 file came out 8-bit and was refused after the whole encode ("lost its HDR in the encode"); the same with VideoToolbox.
- **Add to Queue leaves out a disc it doesn't convert instead of queuing a clean-up that fails**: a disc's tracks go only by converting it, so one kept from converting (Cleanup only, Ignore, a rule, a conversion filter) became a clean-up that "can't run on a disc image"; the dialog's count agrees.
- **Remote worker nodes get the same track check as the server**: a job that removes tracks is checked against the file (and worked out again if it changed) before a node gets it; nodes used the stored indices, so a file changed since its scan could lose the wrong tracks.
- **A clean-up whose file changed since it was scanned reads the file again instead of failing**: it stores the file's tracks in the Scanner again, works out what to remove from them with your rules and runs (or finishes, when nothing's left), dropping direct-play fixes the file no longer needs — before, it failed with "rescan it and queue the cleanup again" (42 clean-ups of files converted in September, whose Scanner rows still listed the source's tracks).
- **Clean-ups of files with fonts attached (anime, mostly) no longer fail when they add a compatibility track**: ffmpeg handed the audio's packets to the font attachments ("Received a packet for an attachment stream", exit 234); attachments are now mapped last, as conversions map them.
- **WebVTT subtitles in MKV files are kept, as SRT**: ffmpeg can't read the track mkvmerge stores them in, so a conversion left them out and a clean-up failed ("Subtitle codec none (0) is not supported", exit 218). They're extracted with mkvextract and merged back; a subtitle format nothing can read is left out of a clean-up too.
- **Files with WebVTT subtitles play in Plex on iOS and Apple TV**: some don't play there at all. The new **WebVTT subtitles** filter (Direct play) finds them and **Fix for direct play** turns the subtitles into SRT, as every conversion and clean-up now does. With **Fix for direct play when converting** on, new files and policies are fixed even when they don't need converting. A clean-up that can't read them fails and keeps the file instead of leaving them out.
- **The Scanner asks before the trash icon on a title's file moves it to the trash**: in the poster view it trashed the file on the first click (the folder view already asked).
- **The queue keeps free space on each share instead of filling it**: it started jobs until a share had 2 GB left (each counted only its own file), and once the share was full it failed every waiting job on it — hundreds in minutes — while the share reached 0 B and took other apps and its mount down with it. A job now starts only if its share keeps **Keep free on each share** (Settings → Notifications, formerly "Disk threshold", 50 GB) after it and the jobs running there; otherwise it waits and jobs on other shares go on.
- **Retry all and Re-request all on the Queue's Failed tab act on every failed job**, not only the first 100 the page had loaded: after 811 failures, 711 stayed failed.
- **Downloads the NZBGet / SABnzbd script queues stay out of the Scanner**: each one stayed listed after Sonarr / Radarr moved it into your library, a title per release folder (a season showed as ten titles of one file). They're no longer listed, and their rows go once the file leaves the download folder.
- **NZBGet and SABnzbd downloads are converted again**: the downloaded script never sent the API key built into it (or the same one set in NZBGet), so Shrinkerr refused it and every download was imported unconverted. The script now says which key it sends, and Shrinkerr's log says why it refused a download client, webhook or worker (no key, or another one).
- **NZBGet's Test Connection works**: the button in NZBGet → Settings → Shrinkerr always failed with "Not running as NZBGet post-processing script". It now checks the Shrinkerr URL and API key and the Sonarr / Radarr Shrinkerr checks tags in, and the downloaded script (one file, no manifest) has the button too. An empty URL there uses the one built into the script, as an empty key does.
- **Download NZBGet Script, Download SABnzbd Script and backup downloads work on your network** when local addresses don't sign in: they were refused ("File wasn't available on site"), though the same browser can show the API key itself.
- **Rules match downloads by their show**: a download the script queues is still in NZBGet's folder, so a rule's Sonarr / Radarr tag and Media directory conditions never matched it and it got your default settings. The script sends the series or movie it found in Sonarr / Radarr, and those conditions use its tags and folder.
- **Posters keep loading as you scroll a long list**: every title scrolled past was fetched first, in order, so half way down the posters on screen waited behind all of them, and one failed request stopped the rest until you scrolled again. The poster view now fetches what's on screen first, gives up on a request after 30 seconds, and tries titles that didn't come back again 10 seconds later.
- **A title's ⋯ menu leaves your selection alone**: ignoring (or rescanning, or queueing…) one title unticked every other title you'd picked. They stay ticked now, and a title you ignore, remove or trash from its menu is unticked.
- **Select all, then Ignore, Rescan, Rename or a Sonarr / Radarr action** said nothing was selected, or did nothing: they act on every file the filter lists now (Ignore in one go, however many).
- **Files Shrinkerr cleaned up or converted keep their Added date**: a rescan dated each by Shrinkerr's rewrite, so they showed as newly added (top of Newest, in Added: last 7 days). Files rewritten since their last scan are covered too.
- **Two conversions finishing together keep their before / after frames**: each deleted the other's while it was still finishing its checks, and both jobs said their frames were deleted.
- **NVENC encodes aren't held to 10 Mbps, or 33 Mbps in 4K**: left to choose, NVENC used HEVC level 4.0 for 1080p and kept every encode under its bitrate, whatever the CQ — grainy films came out the same at CQ 14 and 23 and missed the VMAF target; 4K encodes stayed under about 33 Mbps. Encodes now use level 5.1 (4K its high tier, up to 160 Mbps, as UHD Blu-rays do).
- **NVENC encodes don't band dark, flat scenes**: fog, night skies and dark walls came out in visible steps, and VMAF doesn't notice them, so a VMAF target didn't help. **Settings → Video → Anti-banding** gives flat areas the bits they need: Light by default (files often 10–30% larger), Strong, or Off; a rule, or Add to Queue for the files it adds, can choose its own.
- **A disc's VMAF is measured on the right frames**: the after-conversion check jumped by time into the disc and compared another scene (a fine encode scored 1.8). It now compares frames by number, read from the start, ten minutes in at most; the SSIM/PSNR cross-check reads the same frames (it read the raw ISO for minutes, and its PSNR compared the original with itself).
- **The VMAF target measures every sample right**: samples were paired with their encodes by timestamps, and The Nest's (cut from a VC-1 remux, without a start time) compared each frame with the next — 31 at every quality, so the search took the most compressed one (CQ 37). Samples are compared frame by frame now, and samples that still score impossibly low aren't trusted: the job keeps its own quality.
- **A resized encode is scored at its own size**: VMAF scaled a 4K film's 1080p encode back up to 4K and counted the resolution the rule dropped as lost quality — 68.8 after the conversion, and VMAF target samples too low at every quality to be trusted, so the search gave up. The original is now brought down to the encode's size for the compare, in the search, the check after a conversion and the SSIM/PSNR cross-check — and a test encode that resizes gets a VMAF score (it had none).
- **The report says when the VMAF target's samples weren't trusted**: samples that scored too low at every quality to be measured right were reported as "a sample couldn't be cut or scored"; the details now say how low they scored.
- **A job's details name the original's codec**: the Codec row said "x264" for every original (an HEVC remux too); it now shows the file's own, as the Scanner names it.
- **Scrolling past open jobs in the Queue is smooth**: an open job that scrolled back into view reloaded its details and grew 300 px, and the page jumped back and forth with many jobs open. Open jobs now stay loaded, keeping an open ffmpeg output or before / after too.
- **Converting ignored files keeps your encode rules**: Add to Queue's "Override rules", ticked to convert an ignored film, dropped every rule for the whole batch, and films queued beside it lost their rule's preset (P3 instead of P4). Converting ignored files now lifts only what kept them from converting; the first encode rule that matches each file still applies.
- **A waiting VMAF target job says the target finds its quality**: its "what will happen" named the CQ it was queued with ("P3 / CQ 27"), which the search replaces.
- **What will happen says what becomes of Dolby Vision**: with Convert to HDR10 chosen, neither Add to Queue nor a waiting job mentioned that a conversion drops it and converts the HDR10 under it. Both now say whether it's dropped, kept, or the video isn't converted and why (a waiting job's size then counts only the tracks).
- **A converting job's card says what it does with lossless audio**: "Lossless → EAC3" came from Settings alone, so it showed on a job set to keep it, and on TrueHD Atmos, which stays lossless; it now follows the job, as its "What will happen" does.
- **A rule's folder condition fits the page**: its list was as wide as the longest media folder's path and pushed the page sideways.
- **DTS-HD MA is converted even when ffmpeg can't name it**: a DTS track ffprobe reported with an unknown profile was taken for lossy DTS, so "Convert lossless audio" left a "DTS-HD MA 5.1" as it was; the track's title now says what it is when ffprobe can't.
- **A restored ISO is a disc again**: Restore original brought an ISO back without its disc type, so the Scanner's Disc / ISO filter didn't count it, and its row kept the converted file's tracks; a restored original is now read again, and one restored before this fix is read again at start-up (a film queued from such a row was converted with nothing removed).
- **The running card shows the quality really used**: the VMAF target while it searches, then the quality it chose — not the job's queued CQ — and a new step shows at once (the card said "VMAF analysis 99%" while the cross-check ran).
- **Advanced Search suggests your library's values**: Genre offered only its example, "Documentary"; Genre, TV network, Country, Plex label, Actor, Director and Studio now suggest what's in your library.
- **VMAF compares each frame with the same frame of the encode**: when a file's video starts off the frame grid (a recording cut at a keyframe), its encode's frames sit a fraction of a frame away, and some sample windows compared every frame with its neighbour — VMAF 43–59 on fine encodes (a good encode could be rejected). The encode is moved onto the source's grid before the compare, in Remeasure and the VMAF target search too.
- **Cancel stops a health check**: a thorough check ran to the end and recorded its verdict — its ffmpeg wasn't the job's to stop. Cancelled, it stops at once and records nothing, and the prompt and toast say "health check", not "conversion".
- **A thorough health check isn't marked corrupt for ffmpeg's "Last message repeated N times"**: it's the line before it said again, not an error of its own; repeated audio glitches now count toward the limit too.
- **A job's health check shows its warnings**: a check that found only warnings (the file plays) read "Healthy" in the job's report, without them, beside the row's warnings icon. It now says Warnings and lists what was noticed.
- **E-AC3 audio that plays fine isn't marked corrupt**: the health check allowed the decoder's "expacc N is out-of-range" but not the same check's "exponent N is out-of-range" (a negative N too), which streaming releases trip too.
- **A clean-up keeps the start of a broadcast recording's video**: a remux dropped the video before the first keyframe — an HDTV capture starts mid-GOP — so each episode lost its first second or so, and the health check then marked it corrupt ("mmco: unref short failure"). The language writer's remux dropped them the same way. A file a clean-up already cut plays fine and is no longer marked corrupt for it ("mmco: unref short failure" is a warning).
- **A clean-up doesn't mark the file converted**: it copies the video, but marked the file converted and not needing conversion, so the next Add to Queue for an XviD was a clean-up again. Files marked that way need converting again (once, at start-up). Add to Queue says when SRT copies replace the image subtitles instead of "no tracks are removed".
- **A clean-up that adds to the file isn't ignored**: merging a sidecar subtitle (or adding an SRT copy or a stereo track) can make the file larger, and the clean-up then marked it ignored as "no savings" — so it was never converted — and showed the kept output as "discarded". Files ignored that way are converted after all (once, at start-up). A sidecar DVD subtitle being merged gets its SRT copy too, read from its own stream.
- **Select all, then untick one title** with filters on or in the poster view left every title unticked (the rest were still selected, a level below the rows the view shows); every other title, season and file now stays ticked.
- **The NZBGet and SABnzbd script downloads work in Docker** (Settings → Integrations): the images never held the scripts, so the download failed.
- **Filter menus**: a name cut short shows in full on hover; Subtitles has **No subtitles** (none in the file or beside it) and Audio has **No audio** (a broken download, mostly); the Scanner's "Detect selected" says what it does ("Detect unknown languages"); an opened poster's outline no longer starts a couple of pixels high while its files load.
- **A film whose IMDb id changed still matches**: when TMDB doesn't know the IMDb id in a folder's name and its only film of that title and year has another id (IMDb merged a duplicate), it's taken; it was left unmatched ("Summer of Soul (2021)"). Several films of one title and year are still told apart by the id.
- **Signed out mid-use, the app said so**: when a session ended while Shrinkerr was open, every page showed an empty library ("No files scanned yet", endless spinners) instead of the sign-in page. A request turned away now brings up the sign-in page, and a session in use is renewed, so it lasts 30 days from the last visit rather than from signing in.
- **Pause on stream asks the media servers every 15 seconds**: it asked Plex for active streams twice a second while both encode slots were busy, and every request went to the log. Requests to Plex, Sonarr, TMDB and the like are no longer logged one by one.
- **Remote workers deleted originals** even with "keep originals" or trash on; they follow the server's setting now, and track cleanups follow a rule's originals policy (0.9.158 made cleanups keep originals on the server).
- **A conversion or cleanup whose source read stalled could replace the original with a truncated file**; such outputs are rejected now and the original kept.
- **A scan no longer empties the library when a share isn't mounted or a folder can't be read**: a folder's rows are kept when it would lose more than half of them, or can't be listed.
- **A queued file that's moved or deleted leaves the list and the queue**: moving queued shows to another share listed every episode twice, still queued, until the queue reached each job and failed it. A queued file that's renamed keeps its job, and a share that comes up empty because it isn't mounted yet keeps its files and queue.
- **New AV1 files show up in the Scanner**: the watcher left them out, and probed every one again every 5 minutes; a full scan already listed them.
- **Plex, Jellyfin, Emby, Sonarr / Radarr and Maintainerr are read every few hours**, not only after a full scan (hours on a big library): the Not watched in, Plex, Sonarr / Radarr and Leaving soon filters showed nothing until one had run.
- **The Title lists fill in for every title**: country, all of its genres (it was the first three), network and show status are looked up in the background, a few minutes after start-up and every few hours (the first time takes a while on a big library). Films had no country, titles matched through Plex had none of them, and titles found before were never looked up again. TMDB's combined TV genres count as their parts — Action & Adventure is Action and Adventure, Sci-Fi & Fantasy is Sci-Fi and Fantasy, War & Politics is War and Politics, Science Fiction is Sci-Fi — and filters saved with them keep working. Refresh Posters no longer replaces a Fix match or a Plex match that has no poster image.
- **DVD / Blu-ray rips and files loose in a media folder get their own poster and title details**: a disc rip was looked up on TMDB as "VIDEO_TS" or "BDMV", and the files loose in a media folder all got the details of whatever matched the library's name ("Movies") in the Title lists. Posters and details stored under those names are looked up again once.
- **Posters and title details come from the right title**: a title in Plex with the same name — a remake, another year's film — gave its poster (Buddy (2026) showed the 1997 film's). TMDB now decides which title a folder is — by the ids in its name, else the ids Plex gave its files when Plex's title and year are the folder's, else its name — and Plex supplies that title's poster. Release-style names (`Movie.Name.2019.1080p…`), season packs and season folders in other languages (`Staffel 1`), files loose in a media folder, a year only in the file name and names written a little differently ("Mission Impossible", "Amelie", "Fast and Furious", a film's original title) find their title; a remake without a year in its name is told apart by the file's runtime, and a folder named with an IMDb id no longer gets a title — poster or original language — with another one; the original language is the poster's title's. Titles TMDB doesn't know (home videos, concerts) keep Plex's match and poster. When Plex doesn't answer, a title keeps TMDB's poster until the next poster refresh gets Plex's. Plex matches made before are looked up again once.
- **Estimates count a resize**: a 4K file converted to 1080p was estimated as if it kept its size (55% saved where it saves 85% or more), in Add to Queue, the queue and the Scanner's savings card. The resolution chosen in Add to Queue, a rule's or the default target resolution now counts, and how much a resize saves is learned from your own resized conversions.
- **Estimates use the quality a job encodes with**: a job without its own quality was estimated at the default encoder's setting, not its own encoder's, in the queue and in Add to Queue (an NVENC job at CQ 36 beside a libx265 default at CRF 25 was estimated at about 55% saved instead of 80%).
- **A new file that can't be read shows up as corrupt**, as a full scan lists it, once it has failed twice and hasn't changed for an hour: the watcher tried it again every 30 minutes and never listed it, so it couldn't be found or replaced.
- **Old files that can't be read aren't New**: films broken for years showed under Added: New and in the new-files count when the watcher listed them, and as Not API matched; their original language is looked up now, by the watcher and full scans. An open title whose files fail to load says so, with Retry, instead of "No files found".
- **Backups**: "keep originals for N days" could delete a backup minutes after it was made, disc backups never expired, a backup folder inside a media folder let expiry delete media (now refused), "Delete backups" always failed, and a backup could replace an earlier one of the same name.
- **Track cleanups could remove the wrong tracks**: after Sonarr / Radarr replaced the file, after a conversion that kept the file's name, when language codes were spelled differently (`de-DE`, `.is.srt`, 2-letter TMDB codes) or after a manual Fix match. Jobs now check the tracks are still the ones you picked.
- **Track choices you made by hand survive rescans**, and editing a file's tracks updates the cleanup filters.
- **Renaming**: subtitle files move with a renamed video (and the preview lists them), nothing is renamed onto an existing file, and "Also rename folders" no longer renames the wrong folder (a show folder to "Season 01", a shared movie folder). A pattern keeps its " - " separators — `{SeriesTitle} - S{season:00}E{episode:00} - {EpisodeTitle}` came out "Show S01E01 Title", the default TV pattern too — and only the separators an empty token leaves are removed. The codec and source are spelled as the file name has them: h265 stays h265 (x265 is that encoder) and WEBDL stays WEBDL.
- **Dolby Vision files are no longer ruined by a re-encode** (profile 5 turned purple and green, the others lost Dolby Vision), and an output that lost its HDR is thrown away.
- **Auto-queue, the download scripts and the webhooks queue files like Add to Queue** — with your rules, conversion filters, subtitle settings and the original language from TMDB — instead of each deciding on its own.
- **Remote workers**: their conversion details and VMAF rejections are kept, Sonarr / Radarr are told, cancelling and pausing work (a paused node's job returns to the queue), failures notify, they detect Quick Sync / VAAPI and get the same settings as the server, and unresponsive workers are noticed within minutes; a job can no longer run on two nodes at once.
- **Rules on Sonarr / Radarr tags, watched status and Jellyfin / Emby tags never matched**, so a "skip" rule on them protected nothing.
- **Fewer freezes on NAS storage, and a faster app**: disk-space checks, disc probes, poster lookups, the watcher and renames no longer read the NAS on the app's main thread, full scans skip unchanged files, big folders open in milliseconds, and the web app loads a third of what it did.
- **Light mode is readable**, and the app works on phones, from the keyboard and with a screen reader.
- Each encoded audio track gets its own bitrate (lossless audio converted to EAC3 640k came out at 96k next to a 96k track).
- DVD (VobSub) subtitles are read on the standard image too, and non-Latin Blu-ray subtitles (Chinese, Japanese, Korean, Russian, Arabic) are recognised.
- **A VobSub `.idx` / `.sub` pair is a track per stream, with the languages its `.idx` names** (`id: it`), as players read them: one with Italian, English and French showed as one UND track that OCR couldn't identify, and a conversion merged all three with the first re-tagged und. Merging maps each kept stream once, and deleting merged subtitles takes the `.sub` too.
- **Detect languages**: DVD (VobSub) subtitles, embedded or a `.idx` / `.sub` pair, are read from their first 20 minutes first, as Blu-ray ones are (every image in the film was OCR'd, twice when the first pass found nothing); an external subtitle that stays unknown says why, as embedded tracks do; and a title whose file already names its languages, while Shrinkerr still had them as unknown, is brought up to date instead of staying under Unknown language with no explanation.
- **Every audio track has a bitrate, and removing one counts what it saves**: AAC, Opus, FLAC and TrueHD tracks in an MKV showed none (ffprobe reads none for them) and removing one counted as saving nothing. They're measured from ten seconds in the middle of the file, as files are scanned, and once in the background for files scanned before.
- **DVB subtitles (TV recordings) are read with OCR**: Detect languages called them an unsupported format, and Fix for direct play counted them as image subtitles but couldn't make SRT copies of them.
- Request replacement refuses when Radarr would delete a different file than the one you picked.
- Advanced Search: "Matches regex" is a real regular expression, "Filename" searches the name only, and "audio codec is not X" means no track is X.
- Advanced Search: a yes / no condition saved without a value (the form showed "Yes") means "Yes". An "HDR" view saved that way listed every file without HDR.
- A changed list of audio languages reaches new scans without a restart.
- Moving the original-language audio first counts as queued work, so a discarded larger encode no longer loses it.
- Filter counts match their lists everywhere: the tree, the lists, Add to Queue, estimates and health checks.
- A job's own quality (presets, rules, content type) reaches Quick Sync, VAAPI and VideoToolbox.
- Widescreen films get the right resolution (a 1920×800 film counted as 720p).
- The Dashboard's VMAF card and library names work.
- The Dashboard's source cards and Add to Queue's By Source count discs and ISOs as "Disc / ISO" (they were Other), and Add to Queue counts a Blu-ray Remux as Remux, as the Dashboard does; the Resolution card takes a conversion's source size when the name doesn't say (a disc's never does), not Unknown.
- Sizes and times read the same everywhere, in your language.
- On installs without an API key or password, the Monitor's node cards and the Nodes page's actions work.
- The health check after a scan is no longer cancelled as a hung scan after 15 minutes.
- Removed settings that never did anything: "Downmix surround to stereo", the audio "Keep unknown/undefined tracks" switch, the NZBGet card's Enabled switch and Settings → Video's Target Codec. With "Remove unwanted audio tracks" off, language detection and audio conversion stay visible.
- The NZBGet / SABnzbd scripts convert downloads whose Sonarr / Radarr tag check is off (they skipped them), and the script and backup downloads work with reverse-proxy sign-in.
- NVENC works in containers started with `--gpus all` (the image asked the NVIDIA runtime for compute only), and worker containers report healthy.
- Documentation and in-app help were checked against the app and corrected.
- Saving one Settings section no longer undoes another's just-saved value, failed saves say so, and turning on password login without a username and password is refused (it locked everyone out).
- The queue remembers whether it was running or paused across restarts, and nothing un-pauses a queue you paused.
- "Clear done" asks first and keeps your history (Dashboard totals, Undo, Converted); failed and cancelled jobs are still deleted.
- "Select all" in the Scanner with two folders unticked no longer re-selects the first, and shift-click ranges in the Queue pick the right jobs.
- Content-type and resolution-aware quality settings save, and the Jellyfin / Emby refresh and empty-trash toggles show their state.
- Two ISOs in one folder get different output names, and a conversion never replaces an unrelated file that has its output's name.
- Blu-ray / DVD conversions are VMAF-checked again, spoken-language detection works on discs, Undo puts a disc back where it was, and DVD audio and subtitle languages match the right tracks.
- A Blu-ray / DVD rip in a release folder converts into the movie folder, named after the movie, and only the disc's own folders are removed.
- A conversion whose original can't be backed up or removed still succeeds (the original is kept), a finished conversion never runs again after a restart, and Retry only re-runs failed or cancelled jobs.
- A database hiccup after a conversion no longer re-queues it, and a file whose streams couldn't be read isn't converted without its subtitles.
- Cleanup jobs merge sidecar subtitles too, when that's on.
- A conversion or cleanup stuck on a stalled share is stopped after 30 minutes without progress.
- "Search missing" searches only the selected series.
- The watcher skips what a full scan skips (converted files were re-added), and videos beside a Blu-ray / DVD folder show up.
- A renamed or moved file keeps its Scanner row: match, track edits, health and ignore.
- Duplicate detection no longer flags episodes of different seasons, trailers, samples, CD parts or extras folders (a show's Specials/Deleted Scenes, a film's Featurettes); files flagged by the old rules are recounted once on start-up.
- Sidecar subtitles attach to the right video (`Saw II.eng.srt` isn't `Saw.mkv`'s), and names like `.English`, `.pt-BR` and `.forced.en` are understood.
- NZBGet / SABnzbd and add-by-path jobs use your source codecs and default encoder.
- The test encode in Add to Queue encodes exactly like the job will.
- Savings estimates agree everywhere and use your default encoder's quality.
- New installs start on the best encoder the host has, and Settings says when the chosen one isn't available.
- Failed actions show an error; Settings and Schedule offer Retry when they can't load; a crashed page shows an error instead of a blank app.
- Start no longer leaves "Starting…" cards spinning, and the Queue no longer looks busy after a job ended unseen.
- A cover image stored before the film no longer replaces it, and Motion-JPEG camera videos aren't marked corrupt.
- FLV, VP8, MPEG-1, H.263 and Motion-JPEG files can be selected for conversion.
- Original-language lookups by title search the right name and check the match; a rate limit isn't remembered as "no match".
- Scans skip hidden and system folders, including Shrinkerr's own backups and NAS recycle bins.
- Activity search treats `%` and `_` as plain characters; a VMAF cross-check that times out stops; Settings' test encode no longer hangs on long output.
- On phones the header stays put and the Scanner tree and poster grid render; tree rows stay on one line; the path picker keeps the Scan button on screen; the development version label fits the sidebar.
- Fix match's title and year fields are as tall as its Search button.
- Add to Queue's quality slider fills to its value when it moves on its own (Force re-encode taking a rule's quality, Reset); the fill stayed where it was.
- Settings' checkbox labels line up with their checkboxes (some sat a few pixels high).
- The checkbox on posters shows on dark posters too, and turns purple when you hover the poster.
- A clean-up that found nothing left to do still runs the post-conversion script and shows in Activity as completed.
- **Cumulative space saved ends at your total**: the Dashboard's chart started at 0 ninety days back, so it showed those days' savings under a card with the total.
- **Clean-ups give unknown tracks their language**: the remux after a conversion that kept the video left the audio "und" though the conversion had detected it, a clean-up never detected any (as "Auto-detect languages" says it does), and an SRT read from an unknown image subtitle stayed unknown.
- **A BR-DISK remuxed to MKV is named a Bluray Remux** (with its resolution; a DVD-R a DVD Remux): it kept "BR-DISK", so Radarr took the MKV for a full disc. A remux never replaces another file that has its new name.
- **Add to Queue's VMAF target names a rule's score**: with Settings' target off it read "Settings: off" over "What will happen" saying a rule's VMAF target 95; it now reads "Rule: 95" (and Settings' beside it when other files follow Settings).
- **Add to Queue's priority is the one you pick**: files added at High went in at Highest when their rule said Highest, and the dialog never said so. Priority now starts on Auto, which names what the rules give (e.g. "Auto · Normal · Rule: Highest"); Normal, High or Highest picked there is every file's, over the rules.
- **A file stays listed when a folder listing misses it**: the watcher deleted a restored ISO's row because the NAS's listing of its folder left it out for a moment; it came back ten minutes later as a new file. A file still on disk keeps its row.
- An ISO's Added date is its own; it took its media folder's.
- **The remote worker command starts with media folders under different top-level folders**: it mounted the library at "/", which Docker refuses; each top-level folder is mounted where the server sees it, with its own field for where it is on the worker.

## [0.9.165] — 2026-12-28

### Fixed
- **A file that's already converted isn't converted twice when the Scanner is out of date**: when the Scanner still had a file's old codec, Add to Queue encoded Shrinkerr's own HEVC output a second time. The job now looks at the file first, on the server and for remote workers, corrects the Scanner and leaves the file alone; tracks still to remove show up in the Scanner. Re-encode still converts it.
- **A rescan no longer marks converted files as files to convert** when HEVC is ticked under Convert from.
- **Select all in the Scanner keeps to the search**: with a title searched for, or an advanced search, Add to Queue and the health checks took everything in the filter, and Trash files and Remove could take files in folders you had open before searching.
- **Restoring a backup on a busy server restores all of it**: with the database in use, the old one's log could be replayed onto the restored one, keeping the old data or damaging the file.

## [0.9.164] — 2026-12-27

### Fixed
- **Shrinkerr no longer freezes with a Sonarr or Radarr on Windows**: with a path mapping to a Windows folder (`/media/TV=D:\TV`), looking up a file's series or movie after a conversion, or for Replace, Upgrade or a missing-episode search, never ended and Shrinkerr stopped responding. The lookup ends now, but still doesn't find the title there, so Sonarr / Radarr isn't told to rescan it; that comes with 0.10.0.

## [0.9.163] — 2026-12-03

### Fixed
- **NZBGet and SABnzbd downloads are converted again**: the script from Settings → Download NZBGet Script / Download SABnzbd Script never sent the API key built into it (nor the same key set in NZBGet), so Shrinkerr refused every download and it was imported unconverted. After updating, download the script again and replace your copy.
- Shrinkerr's log now says why it refused a download client, webhook or worker node (no API key sent, or a different one), never the key itself.
- An API key saved with a space or line break around it no longer turns every request away.
- **NZBGet's Test Connection works**: the button in NZBGet → Settings → Shrinkerr always failed with "Not running as NZBGet post-processing script". It now checks the Shrinkerr URL and API key and the Sonarr / Radarr Shrinkerr checks tags in, and the downloaded script (one file, no manifest) has the button too. An empty URL there uses the one built into the script, as an empty key does.

## [0.9.162] — 2026-11-04

### Fixed
- **MP4s with text subtitles convert when a sidecar subtitle is merged**: with "Merge external subtitles into video" on, a file with MP4 text subtitles (mov_text) beside a sidecar such as `.eng.srt` failed with "Subtitle codec mov_text is not supported" — the merge's catch-all subtitle copy overrode converting the MP4's subtitles to SRT.

## [0.9.161] — 2026-11-03

### Fixed
- **Scans keep what they find**: the scan ran as a copy of the server process and shared SQLite's record of its locks; when the server's connections closed mid-scan, the scan's writes were lost — a rescan said it had saved the folder and left the old track lists, so clean-ups failed with "tracks changed" — and with the server busy they could corrupt the database. Scans now start in a fresh process.

## [0.9.160] — 2026-11-02

### Fixed
- **Intel Arc and Flex GPUs**: both images now ship Intel's media driver 25.2.4 instead of the older one from Debian / Ubuntu, which failed to start on Arc and Flex cards. Older Intel GPUs (Broadwell and newer) keep working.

## [0.9.159] — 2026-10-30

### Security
- The live-updates and log connections now need the API key when one is set and password login is off; they were open to anyone who could reach the port.

### Fixed
- **An API key no longer locks you out**: with no username and password set, the sign-in page asks for the API key, and changing the key or switching the password login off in Settings keeps your browser signed in. A new key also replaces the old one at once instead of a minute later.

## [0.9.158] — 2026-10-10

### Fixed
- **Originals the trash couldn't take were deleted**: with "move to the trash", an original — a converted file, an ISO or a disc folder — that the trash refused (no trash folder on the share, a cross-device move) was deleted for good. It's kept in the backup folder now.
- **Audio / subtitle cleanups ignored "keep originals"**: they only ever trashed or deleted the original. They now keep it in the backup folder like a conversion does, and the job can be undone.
- An audio / subtitle cleanup whose original couldn't be removed afterwards was reported as failed, so Retry cleaned the already-cleaned file again; it now succeeds and keeps the original.

## [0.9.157] — 2026-10-08

### Security
- Custom ffmpeg flags can no longer add inputs, outputs or file names (they could overwrite files on the server), and encodes run in an empty scratch folder.
- Custom ffmpeg flags and the post-conversion script can only be changed when signed in with the password — not with the API key alone, which is in your download-client scripts.
- Settings import runs the same checks as saving in Settings and never imports credentials or auth settings.
- A backup restored without signing in with the password no longer brings back its post-conversion script or custom flags.
- Renaming only touches files and folders inside your media directories and never renames a media directory itself.
- A target resolution or filename suffix can no longer place a converted file in another folder.

### Fixed
- The System settings page shows why a save was rejected instead of failing silently.

## [0.9.156] — 2026-10-08

### Fixed
- **Ticking audio/subtitle tracks in the Scanner could save an outdated track list** (e.g. after relabeling a language), queueing the wrong tracks for removal — the panel now saves exactly what it shows.
- Shrinkerr refuses to remove every audio track from a file (and the file panel warns when all are ticked), and Cancel now stops audio-cleanup jobs.

## [0.9.155] — 2026-10-08

### Security
- **Fixed two unauthenticated holes: a path traversal that could download any file the app can read (including its database), and a Plex image-proxy flaw that could send the Plex token to another host.** If your instance was reachable from outside your network, rotate your API key/password and Plex token.

### Fixed
- Remote workers' audio cleanup kept the tracks marked for removal and dropped the rest.
- Setting or detecting a track's language no longer marks the native-language tracks for removal.
- Renaming never overwrites an existing file or folder, and the post-conversion audio-tag rename no longer alters titles ("Octopussy" → "OctEAC3sy").
- A job that can't find its own output no longer adopts another job's in-progress file.

## [0.9.154] — 2026-10-08

### Fixed
- **Queued Blu-ray/DVD folders show the title instead of "index.bdmv"**, and the Plex poster shrink no longer re-runs (and re-logs) on every restart for posters Plex can't return smaller.

## [0.9.153] — 2026-10-08

### Added
- **Disc images that can't be read now show up in the Scanner as "Unreadable"** with the reader's error and a workaround, instead of silently never appearing (they're also counted under Corrupt).

## [0.9.152] — 2026-10-08

### Fixed
- **DVD ISOs that never showed up in the Scanner are now picked up** — the main feature's VOBs are read straight out of the ISO (like DVD folders), so discs whose first title is padding or whose UDF directory is damaged no longer fail to probe.

## [0.9.151] — 2026-10-08

### Fixed
- **Plex posters are cached at poster size instead of full resolution** — they averaged ~0.8 MB each (up to 10 MB) and could make up most of the database and every backup; existing ones are shrunk in the background and the space is reclaimed on the next restart.

## [0.9.150] — 2026-10-08

### Fixed
- **The weekly backup no longer freezes Shrinkerr** — zipping a large database ran on the main loop, so pages (e.g. the Queue's Completed/Failed tabs) hung for minutes while it ran.

## [0.9.149] — 2026-10-08

### Fixed
- **A busy database no longer fails a running conversion** — a timed-out progress write is now skipped instead of failing the encode (and orphaning its ffmpeg); write transactions held over 5s are logged with their source to pin down the holder.

## [0.9.148] — 2026-10-04

### Fixed
- **Converted BR-DISK / DVD-R files now get a resolution in their name** (e.g. "Movie (1985) 1080p Bluray … h265"), and widescreen discs (1920×800) are labelled 1080p instead of 720p.

## [0.9.147] — 2026-10-03

### Fixed
- **.mpg/.mpeg, .wmv, .flv, .webm and .asf files are now picked up by the scanner and watcher** (they were silently ignored). **If auto-queue is on, existing files of these types will be queued as they're discovered.** Also, a never-saved "Convert from" setting now means H.264/MPEG-2/MPEG-4/VC-1 everywhere — scans, the watcher and *arr webhooks disagreed.

## [0.9.146] — 2026-10-03

### Fixed
- **Writing a track language could send the original file to the NAS recycle bin.** On some SMB shares, replacing a file in place moves the old one to the recycle bin and then fails; Shrinkerr now never replaces a file in place — it moves the original aside first and restores it if anything fails. **If you saw "Permission denied" language errors before, check your share's recycle bin for the originals.**

## [0.9.145] — 2026-10-03

### Fixed
- **Setting a track language on an MP4 (or other non-MKV) on an SMB/CIFS share no longer fails with "Permission denied"** when the share refuses to replace the file in place; if the file is in use (e.g. playing in Plex) it's left untouched, the language stays pending, and the log says to try again later.

## [0.9.144] — 2026-10-03

### Fixed
- **The log is no longer flooded with `[EXT-SUBS]` lines every few minutes.** Per-file external-subtitle matching detail is now debug-only (the watcher still logs when subtitles actually change), and VobSub pairing no longer makes an extra disk check per file.

## [0.9.143] — 2026-10-03

### Fixed
- **A language that couldn't be written into an MP4/MKV can now be applied with a quick remux.** The "Remux to MKV (apply language)" button only appeared for AVI-type files, so those files could only be fixed by a full conversion; the Scanner's savings label also now shows the selected encoder's settings.

## [0.9.142] — 2026-10-03

### Changed
- **The Conversion Guide in Settings now follows the selected encoder**, with a measured VideoToolbox quality/savings table, QSV and VAAPI guidance, and a correct "Current" summary; VideoToolbox quality help now reflects real-footage tests (q:v 55 ≈ VMAF 92, ~50% smaller).

## [0.9.141] — 2026-10-03

### Fixed
- **Job cards and details show the right encoder settings.** VideoToolbox, QSV and VAAPI jobs (and jobs a node switched to another encoder) were labelled with NVENC's "P6 / CQ 20"; they now show e.g. "q:v 55", "Medium / Q 22" or "QP 22".

## [0.9.140] — 2026-10-03

### Added
- **Running-job cards show encode speed** next to fps (e.g. "150 fps · 6.3x" — how many times faster than real time); audio/subtitle cleanup jobs now show their speed as "85x" instead of mislabelling it as fps.

## [0.9.139] — 2026-10-02

### Changed
- **Faster Queue page with large queues, and smaller downloads everywhere.** Responses are now gzip-compressed (a 5,000-job pending list went from 4.3 MB to 104 KB, the app bundle from 1.5 MB to 410 KB), and the pending list is only re-downloaded when jobs are added or reordered.

## [0.9.138] — 2026-10-02

### Fixed
- **Queue page no longer freezes with thousands of jobs.** Lists now render only the rows on screen (5,000 pending jobs: ~400 page elements instead of ~58,000), the pending list is re-downloaded only when it changes, and the Completed/Failed tabs stopped fetching the entire pending queue; also, browsers now pick up a new Shrinkerr version without a hard refresh.

## [0.9.137] — 2026-09-26

### Changed
- **Queue: the search field now matches the Scanner's** (fixed width, left-aligned), with each tab's Clear/Retry buttons on the same row, right-aligned.

## [0.9.136] — 2026-09-26

### Fixed
- **Queue: the Completed and Failed lists update live again.** Since v0.9.130 new completions only appeared after a page reload; they now slide in within the normal refresh (and right away when you return to the tab) without losing your scroll position.

## [0.9.135] — 2026-09-26

### Changed
- **VMAF now also runs on hardware-decoded jobs** (NVDEC, QSV, VAAPI, VideoToolbox) — the check was always a separate software pass, so the skip was unnecessary. **Hardware-decoded jobs now take a little longer and are subject to your VMAF minimum score.** On a Mac, VMAF needs Homebrew's ffmpeg 9+ (`brew upgrade ffmpeg`).

## [0.9.134] — 2026-09-26

### Fixed
- **The server's own Local node now swaps encoders like remote workers do.** A job tagged for an encoder the host can't run (e.g. NVENC on a Mac or CPU-only box) is encoded with the best available one instead of failing with ffmpeg exit 8; turn off *translate encoder* on the node to leave such jobs for a capable node.

## [0.9.133] — 2026-09-26

### Added
- **Apple VideoToolbox encoder for Macs.** Native macOS installs (not Docker) can pick VideoToolbox in Settings, rules and the queue dialog, with its own quality slider and hardware decode; Mac remote workers advertise it and encode NVENC jobs on it. Also fixes native macOS startup (hardcoded `/app/data`) and quiet-hours encodes on macOS (no `ionice`).

## [0.9.132] — 2026-09-26

### Added
- **The rest of the interface, server messages, and notifications are now translatable (Spanish included).** Every screen, activity/history entries, job errors, API errors and detection notes follow your UI language, and a new Settings → System → Notifications language setting controls outbound Discord/webhook/email text; history recorded before this version stays English.

## [0.9.131] — 2026-09-26

### Added
- **Interface localization, with Spanish as the first translation.** Pick a language under Settings → System → User Interface (English stays the default). The navigation, Dashboard, Queue, and Scanner toolbar/filters are translated; remaining screens and server-generated messages are still English and will follow.

## [0.9.130] — 2026-09-26

### Added
- **Filename search and infinite scroll on the queue tabs.** A search box (server-side, so it covers the full history) filters Pending/Completed/Failed by filename, and Completed/Failed now load more as you scroll instead of being capped — so you can find and page through any past conversion.

## [0.9.129] — 2026-09-26

### Fixed
- **Queue tab switches are fast again and no longer flash "No completed jobs yet" before loading.** A tab switch was blocked by an in-flight poll (deferring the fetch up to 10s), and the Completed/Failed tabs fetched the entire job history unbounded — now a tab change fetches immediately and history tabs load the most recent 200 (counts still reflect the true total).
- **The live queue view updates immediately when you return to the tab.** The WebSocket reconnect timer was throttled to ~1 minute while the tab was backgrounded; it now reconnects on refocus and the socket is no longer torn down on every render.

## [0.9.128] — 2026-09-26

### Fixed
- **Shift-selecting episodes across seasons no longer selects the whole show (10+ season shows).** The range used a plain lexicographic sort, so "Season 2" sorted after "Season 10"…"Season 19" and a Season 1 → Season 2 pick spanned every season between them. It now sorts numerically (matching the display) and scopes the range to the clicked episodes' common folder.

## [0.9.127] — 2026-09-22

### Fixed
- **Trashed originals keep their real filename instead of a `.<name>.replacing` suffix.** v0.9.126 moved the original to a same-dir sidecar before placing the output, so the trashed copy carried the ugly suffix and had to be renamed by hand to restore. It now stages the original in a hidden subdir keeping its real name, so trash/backup preserve the filename; rollback-on-failure is unchanged.

## [0.9.126] — 2026-09-20

### Fixed
- **A failed output rename no longer trashes the original and strands the output as `.converting`/`.remuxing`.** The finalizer disposed the original before renaming the temp into place, so an EACCES rename (seen on some CIFS/SMB mounts) lost the original. It now places the output first — moving the original aside when it occupies the target name — and only then trashes/deletes it, rolling back so the original is never lost. Applies to both the convert and audio-remux paths.

## [0.9.125] — 2026-09-17

### Fixed
- **The per-rule CQ field now allows up to 40, matching the global CQ slider.** v0.9.123 raised the global/estimate CQ caps but missed the rules form, so a per-directory rule still couldn't set CQ above 30. Its cap is now encoder-aware (40 for NVENC CQ, 28 for libx265 CRF, same as the main sliders).

## [0.9.124] — 2026-09-17

### Changed
- **Relabel the slowest NVENC/libx265 presets "(Best compression)" instead of "(Best quality)".** In Shrinkerr's constant-quality (CQ/CRF) workflow the quality is pinned by CQ, so a slower preset yields a smaller file at the same quality, not a better-looking one — "best quality" was misleading and inconsistent with the p7 speed table.

## [0.9.123] — 2026-09-17

### Changed
- **Quality sliders (NVENC CQ, libx265 CRF, resolution-aware CQ, per-job override) now go up to 40 instead of 30** so you can push more aggressive compression on tolerant content (e.g. reality TV). The encoder always accepted higher; only the UI capped it.

## [0.9.122] — 2026-09-11

### Fixed
- **Disc images always need conversion regardless of codec, across every job-creation path.** v0.9.120/121 forced it at scan time and in Add-to-Queue; the webhook (nzbget/SABnzbd), add-by-path, and watcher auto-queue paths still codec-gated discs, so an HEVC/x265 Blu-ray was flagged cleanup-only. All now force conversion when `disc_type` is set.

## [0.9.121] — 2026-09-11

### Fixed
- **A disc row now shows as a conversion in Add-to-Queue immediately, without a re-scan.** v0.9.120 fixed the scan-time flag, but the queue estimate and add-from-scan classifier still read the stored `needs_conversion` column (stale on rows scanned earlier); both now force conversion from the stored `disc_type`.

## [0.9.120] — 2026-09-11

### Fixed
- **Disc images (ISO/VIDEO_TS/BDMV) now always need conversion instead of offering only audio cleanup.** `needs_conversion` was codec-only, and the codec probed through the bluray:/dvdvideo demuxer is often blank/unmatched, so a raw 56 GB Blu-ray was flagged cleanup-only and required ticking force-encode. Discs are forced to convert at scan time and in the bulk recompute.
- **An audio-only cleanup job on a disc now fails with a clear message instead of ffmpeg exit 183** — a disc can't be stream-copy remuxed, so it says to queue a conversion.

## [0.9.119] — 2026-09-06

### Fixed
- **Audio/sub cleanup no longer fails with "source file no longer exists" when an encode is discarded as larger.** When a convert/combined encode grows the file but cleanup is still pending, the cleanup now runs inline in the same job instead of as a deferred follow-up that raced nzbget/Sonarr/Radarr moving the download out from under it.

## [0.9.118] — 2026-09-06

### Fixed
- **Scanner: "Select all" then deselecting one item no longer clears the whole selection.** Deselecting under select-all rebuilt the selection from only the expanded/loaded folders, dropping every unloaded item; it now starts from the full known set (all folder prefixes, or the advanced-search matches) and removes just the one item.

## [0.9.117] — 2026-09-06

### Fixed
- **1080p titles under a "4K"-named folder (or with a UHD edition tag) no longer count as 4K.** The v0.9.116 4K rule matched a 2160p/UHD/4K token anywhere in the path; now an explicit sub-4K tag (1080p/720p/…) in the path overrides a stray 4K token. The count and list filters share one generated predicate so they stay in lockstep.

## [0.9.116] — 2026-09-06

### Fixed
- **The 4K filter now counts scope-ratio 4K titles instead of only 16:9 ones.** 4K was detected by video height (the chip count required ≥2000), so letterboxed 4K (3840×1600, ×1634, …) was miscounted as 1080p — showing ~210 of 800+. 4K is now `height ≥ 1900 OR a 2160p/UHD/4K tag in the path`, applied consistently to the chip count and the list filters.

## [0.9.115] — 2026-09-05

### Fixed
- **A silent NVDEC green-screen decode failure no longer produces a kept-but-garbage output.** NVDEC can choke on certain x264 Blu-ray streams and emit green/blank frames with no ffmpeg error (exit 0), which NVENC compressed to a near-empty video track that the full-length duration guard then rescued. The encode now detects an implausibly-tiny video stream (<50 kbps over a feature-length runtime) and retries once with software decode; genuinely static sources stay tiny on CPU decode too and are still kept.

## [0.9.114] — 2026-09-05

### Fixed
- **A corrupt or empty external subtitle (e.g. a 0-byte `.eng.srt`) no longer fails the whole conversion with exit 183 "Invalid data found".** Each sidecar is now probed before being fed to ffmpeg as an input; unreadable ones are skipped and logged instead of aborting the encode.

## [0.9.113] — 2026-08-31

### Fixed
- **External-sub auto-detection no longer fails running conversions with "database is locked".** The v0.9.107 watcher reconcile held a write transaction open across its entire pass (UPDATE in the loop, commit only at the end), blocking the encoders' progress writes. It now reads, computes in memory, then writes the few changed rows in a short committed transaction with a busy_timeout.

## [0.9.112] — 2026-08-20

### Fixed
- **A re-scan whose TMDB lookup fails no longer re-drifts an API-matched title's tracks (or wipes manual edits).** When the fresh lookup times out, the scan classifies against the heuristic native (the first audio track) while the upsert preserves the stored authoritative native — so a Chinese dub got re-kept on an English show and manual track edits were lost. The persist path now keeps the stored tracks when the stream layout is unchanged, and the one-time authoritative-native heal re-runs once to fix already-drifted rows.

## [0.9.111] — 2026-08-20

### Fixed
- **NVDEC decode failures now fall back to software decode instead of failing the job.** Some interlaced/DVD-rip MPEG-2 streams make the GPU's NVDEC decoder error on every frame ("hardware accelerator failed to decode" / cuvidDecodePicture), which aborted the whole conversion. Those signatures now trigger the existing software-decode retry (NVENC still does the encode).

## [0.9.110] — 2026-08-20

### Added
- **A missing TMDB API key is now surfaced instead of failing silently.** Self-built images ship without the bundled key (it's injected from the maintainer's CI secret), so metadata never matched with no hint why. When no key is available (neither a saved key nor the bundled one), a startup log warning and an app-wide banner ("No TMDB API key configured") now point users to Settings → Metadata.

## [0.9.109] — 2026-08-20

### Fixed
- **Non-native audio tracks are no longer wrongly kept on API-matched titles.** A title whose native was resolved by the API after an older scan classified its tracks against the heuristic native (the first audio track's language) kept that track — e.g. a Chinese dub on an English show stayed marked-keep. A one-time startup heal re-derives audio/subtitle keep-flags for `api`/`manual`/`tmdb-manual` rows against their stored native (only rewriting rows that actually change). **Note:** on a healed row this recomputes keep/remove, so a manual per-track keep you set on such a title may be reset.

## [0.9.108] — 2026-08-20

### Fixed
- **Jobs stuck "running" with a spinner are now self-healed.** A worker task that ended without writing a terminal status left a stale `running` row — a permanent spinner, and the visible running count drifted above the parallel limit. The worker now reaps orphaned `running` rows (local jobs with no live task, past a short grace window) back to `pending` every 60s so they re-run cleanly.

## [0.9.107] — 2026-08-19

### Added
- **The watcher now auto-detects external subtitle files.** Dropping a sidecar sub (`.srt`/`.ass`/`.ssa`/`.sub`/`.vtt`/`.sup`/`.idx`) next to an already-known video is picked up on the next watcher cycle and updates that title's subtitle list — no manual folder rescan needed. Scoped to folders that actually gained subs (reuses the walk's file listing, writes only on change) and restart-safe (reconciles disk against each row).

## [0.9.106] — 2026-08-19

### Fixed
- **A folder rescan no longer health-checks the whole library.** The post-scan inline health-check (when `health_check_on_scan` is on) selected every recently-detected unchecked file across the library, so rescanning one folder swept hundreds of unrelated files. It's now scoped to the folders the scan actually covered.

## [0.9.105] — 2026-08-19

### Fixed
- **CI: fewer, more reliable builds.** Duplicate test runs from a release's paired main+tag push now auto-cancel (concurrency group), both workflows gained job timeouts so a stuck run can't hang for hours, and the ffmpeg download in both Dockerfiles retries and writes to a file before extracting — fixing the transient arm64 build failures under QEMU emulation.

## [0.9.104] — 2026-08-19

### Fixed
- **NVENC image builds again.** BtbN pruned the `n7.1` ffmpeg build from its rolling `latest` release (the pinned download 404'd, failing the tagged nvenc image). Bumped the pinned ffmpeg to `n8.1`. **The nvenc image now requires NVIDIA driver 570+** (n8.1's NVENC SDK); driver 525-era users should stay on an older nvenc tag or update. Carries the v0.9.103 fix.

## [0.9.103] — 2026-08-14

### Fixed
- **Efficient re-encodes are no longer misflagged as "corrupt source."** The undersized-output guard declared any output <5% of the source corrupt — false-flagging a legitimate MPEG-2 DVD/Blu-ray that shrinks >95% into HEVC while keeping its full runtime. It now checks the output's DURATION and only flags a genuinely truncated encode. A startup backfill clears marks the old size-only check set so those titles can be retried.

## [0.9.102] — 2026-08-14

### Fixed
- **Titles with a bogus future timestamp no longer pin the top of the "Newest" sort.** Ripped media dated years ahead (a `VIDEO_TS.IFO` or mkv stamped 2036) sorted above every genuinely-new addition. Future mtimes are now clamped to "now" on scan, and a one-time startup backfill fixes rows already stored. A subsequent full re-scan re-stamps them at scan time.

## [0.9.101] — 2026-08-14

### Fixed
- **Files with a future-dated timestamp are no longer skipped by the watcher forever.** The "skip files newer than N minutes" guard computed a negative age for a bogus future mtime (common on DVD/ISO rips — a `VIDEO_TS.IFO` dated 2036), which counts as "still being written," so the disc/file was skipped on every cycle and never registered. Future/negative ages are now excluded from the skip.

## [0.9.100] — 2026-08-14

### Fixed
- **DVD (VIDEO_TS) folders no longer stay invisible after one slow probe.** A probe failure was blocklisted in memory until the app restarted, so a disc `concat:` probe that blew the 30s ffprobe limit under load (200MB read over CIFS) hid the DVD permanently — how a whole library ended up with zero DVDs. Probe failures now retry after a 30-minute cooldown, and disc probes get a 180s timeout (matching the subtitle-extraction allowance for cold networked reads).

## [0.9.99] — 2026-08-14

### Fixed
- **Empty "NO SUBS" placeholder subtitles can now be cleaned up.** A forced or unknown-language subtitle with ≤1 cue (the junk placeholder some releases ship) is now flagged removable on scan, so an audio/sub cleanup strips it across a whole season instead of always keeping it as a forced track.
- **Unchecking a locked (forced / keep-language) subtitle in the detail panel is now honored.** Cleanup derived removals as "not-kept AND not-locked", which silently discarded an explicit untick of a locked track; it now removes any track you've unchecked.

## [0.9.98] — 2026-07-23

### Fixed
- **Language detection no longer hangs on m2ts/transport-stream files.** Detecting on a raw Blu-ray `.m2ts`/`.mts`/`.ts` routed its PGS subtitles through a full-movie OCR run in a thread that cancellation couldn't kill (a 15-min unkillable hang over a network mount). Detection is now skipped for these convert-first stream containers, with a clear per-track note instead.

## [0.9.97] — 2026-07-23

### Fixed
- **Subtitle language detection no longer times out on large files over a network mount.** Extracting text from a big Blu-ray subtitle track reads ~GBs cold over CIFS/SMB, which blew the 60s extraction timeout (killed → empty → stuck `und`, though a warm retry worked). Raised the timeout to 180s so cold networked reads finish.

## [0.9.96] — 2026-07-23

### Fixed
- **Manually-matched items no longer show as "heuristic".** The file detail labeled any source other than `api` as "heuristic", so `manual`/`tmdb-manual` matches looked unmatched even though they were correctly recorded. It now shows "manual match" (and treats all three as authoritative). This is why re-matching seemed not to "stick" — the match was registering, just mislabeled.
- **Manual match now stores the native language in the right format.** `override_poster` saved TMDB's 2-letter code (e.g. `es`/`de`) instead of the 3-letter ISO 639-2/B (`spa`/`ger`) the rest of the app uses, which broke keep-language matching; it now maps it like the API path does. (Re-match affected items once to correct their stored native.)

## [0.9.95] — 2026-07-23

### Fixed
- **Metadata refresh now matches items that have no ID in their path**, via the title/year search (previously the lookup returned early when there was no IMDb/TVDB/TMDB id, so id-less items never got searched).
- **Manual matching now sticks.** A manual (poster) match always marks the item `tmdb-manual` — even when TMDB has no original_language for the pick — and it now also matches a loose single file (the grid passes the file's own path, whose `<file>/%` prefix matched nothing), so re-matching no longer leaves items on `heuristic`.

## [0.9.94] — 2026-07-23

### Fixed
- **Re-scanning no longer wipes API/manual language matches back to "heuristic".** The scan upsert overwrote native_language + language_source with the freshly-scanned (heuristic) values, so a folder rescan or the watcher re-seeing a file downgraded every TMDB (api) or manual/tmdb-manual match to heuristic. The upsert now preserves an authoritative source/native and only refreshes heuristic/unset rows.

## [0.9.93] — 2026-07-23

### Fixed
- **Original-language lookup falls back to a title/year search when the ID doesn't resolve.** TMDB's `/find` often has no IMDb/TVDB external-ID link for newer titles even though the title exists, so ID-tagged items came back "no API data" and stayed unmatched. When an ID lookup is empty, Shrinkerr now searches TMDB by the parsed title + year (year-gated to avoid wrong matches, the same path manual matching uses), resolving the vast majority of these.

## [0.9.92] — 2026-07-22

### Changed
- **Metadata lookups now log why they return no data** (HTTP status, empty results, or request error), capped per run. Previously IMDb/TVDB `/find` failures were swallowed silently and surfaced only as "no API data", making them undiagnosable.

## [0.9.91] — 2026-07-22

### Fixed
- **Metadata refresh retries unmatched items again instead of skipping them forever.** v0.9.85 permanently marked failed lookups so refresh converged, but that also stranded items a later lookup improvement could resolve (e.g. v0.9.89's TMDB-id support) — so refresh became an instant no-op and TMDB-tagged items stayed unmatched. Refresh now re-tries all still-heuristic items each run; the metadata cache throttles real API load (cached results instant, failed lookups re-hit TMDB only after 24h), and no-id items return instantly. Speed still comes from keeping the api-row re-classification behind `deep`.

## [0.9.90] — 2026-07-22

### Fixed
- **Queue page loaded empty (regression from v0.9.88).** The memoized row lists were placed after the `if (initialLoading)` early return, so their hooks were skipped on the first render and then run on the next — a React hook-order violation (error #310) that crashed the page to blank. Moved them above the early return.

## [0.9.89] — 2026-07-22

### Fixed
- **Original-language lookup now resolves TMDB-tagged items (fewer stuck in "Not API-matched").** The language lookup only recognised `[tt…]`/`[tvdb-…]` ids, while the poster system also reads TMDB ids and `{…}`/`tmdbid-`/bare forms — so items tagged with a TMDB id got a poster but never resolved a language and stayed heuristic. Lookup now uses the same id extraction as posters and supports TMDB-id lookups, so a metadata refresh auto-matches them. (Items with no id in their path still need manual matching.)

## [0.9.88] — 2026-07-22

### Fixed
- **Queue page no longer freezes with a large queue of fast jobs.** Every job-progress WebSocket tick re-rendered the whole page, rebuilding all ~1K pending/completed row elements each time; with many fast audio/sub cleanup jobs firing rapid progress this pegged the browser main thread for minutes. The row lists are now memoized so progress ticks only re-render the active job cards, not the full list.

## [0.9.87] — 2026-07-22

### Added
- **"Disc / ISO" filter.** Shows disc-image content (DVD + Blu-ray, both `.iso` images and BDMV/VIDEO_TS folders) — items Plex can't play directly and that need converting.

## [0.9.86] — 2026-07-22

### Added
- **Loading spinner while manually setting a track language.** Writing a language to an mp4 remuxes the whole file and can take a moment; the file detail view now shows a "Setting track language…" spinner and disables the track's language controls until it finishes, so it's clear it's working and users don't retry.

## [0.9.85] — 2026-07-22

### Added
- **"Dubbed" and "Not API-matched" filters, and incremental metadata refresh.** Dubbed flags items whose TMDB/manual original language has no matching audio track (heuristic-native items excluded — their native is derived from the audio); Not-API-matched shows items still awaiting a TMDB match, split into not-yet-tried vs tried-no-match. Refresh now processes only untried unmatched items and marks TMDB no-matches so it converges instead of reprocessing the whole library; a `deep` option restores the full re-heal.

## [0.9.84] — 2026-07-22

### Fixed
- **You can now reset a track's language back to "und" to re-detect it.** Setting a track to Undetermined was rejected ("A language must be provided"), so a track the old model mis-detected couldn't be cleared and re-run — detection only touches und tracks. Setting und now writes und to the file (and verifies it) so the next detection picks the track up again.

## [0.9.83] — 2026-07-22

### Fixed
- **source_codecs changes now actually recompute needs_conversion.** The recompute read rows by column name, but the settings-update handler's DB connection returns plain tuples, so it raised a TypeError and silently no-op'd on every settings save (since v0.5.4) — leaving needs_conversion stale after widening/narrowing "Convert From". Recompute now reads rows positionally, so it works regardless of the caller's row factory.

## [0.9.82] — 2026-07-22

### Fixed
- **The Whisper device line ("loaded on cuda"/"cpu") now shows in the in-app log.** It was written to the detached worker's stderr, which bypasses the log interceptor and only reached `docker logs`; the worker now sends diagnostics back through the parent so GPU use is verifiable in the UI.

## [0.9.81] — 2026-07-21

### Added
- **GPU-accelerated audio detection on the :nvenc image, plus medium/large-v3 models.** The nvenc image now ships cuDNN so faster-whisper runs on the GPU (`device="auto"`, falls back to CPU), and the Settings dropdown exposes medium and large-v3 — making reliable detection of low-resource languages (e.g. Icelandic) practical. Default model unchanged (tiny).

## [0.9.80] — 2026-07-21

### Changed
- **Audio language detection loads the Whisper model once instead of per clip.** A single persistent, killable worker now serves all clips (released after idle, respawned on timeout/crash/model change), so detection is much faster over large libraries and larger models become practical. Killability (v0.9.21) is unchanged.

## [0.9.79] — 2026-07-21

### Fixed
- **VobSub OCR-yield logging now actually covers VobSub, and PGS OCR is no longer broken.** v0.9.77 added the "srt written but nothing recognised" diagnostic to the wrong helper — it landed in the PGS path (with a `tess_lang`/`tess_langs` name mismatch that raised on every successful PGS OCR) while the VobSub path stayed silent. The diagnostic is now in the VobSub helper, and PGS OCR works again; both paths log their OCR yield.

## [0.9.78] — 2026-07-21

### Fixed
- **Image-subtitle detection no longer fails silently.** A raise inside the OCR call (setup error before the OCR helpers' own logging) was swallowed with no log, leaving the track at `und` with nothing to diagnose; the exception and traceback are now logged as an `[IMG-OCR]` line.

## [0.9.77] — 2026-07-21

### Fixed
- **VobSub (dvd_subtitle) tracks that OCR to nothing now say why.** subtile-ocr can exit cleanly yet write an srt of only timestamps when tesseract recognises no characters in the rendered bitmaps (e.g. an unusual palette — black text — that binarises with too little contrast); that was the one silent path to `und` with no `[IMG-OCR]` line. It now logs the OCR yield (char count + sample, or "no readable text").

## [0.9.76] — 2026-07-21

### Fixed
- **More `.ass` subtitles now detect correctly (e.g. Tagalog).** ffmpeg's ass→srt fallback wraps each line in `<font size="…" color="…">` tags (from the ASS style) and leaves `{\an…}` overrides; over a full episode the repeated "font size color" tokens skewed langdetect to English (en@0.57) so the track stayed und. Subtitle cleaning now strips HTML-like tags and residual override tags before detection.

## [0.9.75] — 2026-07-21

### Fixed
- **A detected subtitle language can now be written to an MP4-that's-named-.mkv.** Such files carry `mov_text` subs, which mkvpropedit rejects ("not a Matroska file") and the matroska remux can't copy ("Subtitle codec … is not supported") — so detection succeeded but the write silently failed. The remux now transcodes `mov_text`/`tx3g` subs to srt, setting the language and normalizing the file into a real mkv.

## [0.9.74] — 2026-07-21

### Fixed
- **VobSub (dvd_subtitle) subtitles that fail to extract no longer go silently to und.** `_extract_vobsub` ran mkvextract with its output discarded and returned nothing on failure with no log; it now logs the reason (exit code, whether the .idx/.sub were produced, and mkvextract's message) so extraction failures are diagnosable.

## [0.9.73] — 2026-07-21

### Fixed
- **A subtitle language write that mkvpropedit rejects (rc=2) now falls back to the ffmpeg remux instead of silently giving up**, and mkvpropedit's error reason is now logged (mkvtoolnix writes it to stdout, which the previous stderr-only capture missed — the log showed a blank reason).

## [0.9.72] — 2026-07-21

### Fixed
- **PGS subtitles that start at 00:00:00 no longer fail to OCR.** pgsrip's `to_time` treated a zero timestamp as "no time" and returned None, so it built a subtitle with a null start and crashed (`SubRipTime() argument after * must be an iterable`), aborting the whole rip — the track stayed und. Patched to treat 0 as a valid time.

## [0.9.71] — 2026-07-21

### Fixed
- **Language detection on `.ass` subtitles no longer mis-reads them as English.** The extractor returned the raw ASS script (the English `[Script Info]`/`Style:`/`Dialogue:` structure), so langdetect saw mostly English and left the track und; it now strips ASS structure to dialogue-only text.
- **Malay subtitles are now detected as Malay (`may`).** langdetect has no Malay model and read Malay as Indonesian or und; a Malay-vs-Indonesian discriminator now tags clear Malay, without mis-tagging genuine Indonesian.

## [0.9.70] — 2026-07-19

### Fixed
- **Metadata refresh now updates which tracks are kept when it corrects a native language.** It only changed the language label, leaving the keep/remove flags computed against the old (wrong) native — e.g. a show heuristically matched as Portuguese kept its Portuguese track and marked the real Korean one for removal even after the refresh set the native to Korean. The refresh now re-classifies the tracks against the corrected native, and also heals already-API titles whose classification had drifted (rewriting only when it actually changed).

## [0.9.68] — 2026-07-19

### Changed
- **Language detection no longer masquerades as a native-language source.** It set `language_source='detected'`, conflating "detection ran" with the native language's provenance — which hid that the native was still a heuristic guess and excluded the title from the heuristic→API refresh. Split into a separate `tracks_detected` flag; `language_source` now means only native provenance (api/heuristic/manual). Detection also no longer downgrades a TMDB- or user-set native to a heuristic guess. Existing `detected` rows migrate to `heuristic` + `tracks_detected=1`.

### Fixed
- **A cleanup job that removes both audio and subtitle tracks is now labelled "Audio + Sub cleanup" instead of "Remux."** The both-removals case fell through to the remux label.

## [0.9.67] — 2026-07-19

### Changed
- **A single-folder rescan no longer triggers the full-library Plex sync + poster prefetch.** Those are full-scan concerns (rule-referenced labels/collections/watch-status across the whole library); re-running them for one folder was redundant. Full scans are unchanged.

### Fixed
- Made two ffmpeg-progress unit tests deterministic (they derived a start time from `time.monotonic()`, which is small in a fresh CI container and made the tests flaky).

## [0.9.66] — 2026-07-19

### Fixed
- **A scan no longer sits at "Scanning… 100%" for minutes after probing finishes.** The post-scan Plex watch-status sync and poster prefetch ran inline before the scan task returned — so on a large Plex library the UI stayed "scanning" (with no feedback) for minutes while a full network sync ran, even for a small folder rescan with no jobs running. Those best-effort steps now run detached, so the scan reports done as soon as the files are probed.

## [0.9.65] — 2026-07-19

### Fixed
- **"Refresh metadata" now also upgrades titles you'd run language detection on.** It only re-checked `heuristic` rows, but running detection flips a title to `detected` (its native language is still a heuristic guess, and the UI shows both as "heuristic") — so detected TV shows were silently skipped and only a rescan fixed them. The refresh now includes `detected` rows too (`manual` overrides are still left alone).

## [0.9.64] — 2026-07-19

### Fixed
- **A folder rescan no longer appears to hang for minutes under write contention.** The scan's best-effort end-of-scan maintenance sweeps (orphan cleanup, duplicate detection, converted-flag restore) waited up to 60s each on a contended write lock — ~3 minutes stuck at "100%" while conversions ran. They now fail fast (10s) and are redone by the next full scan; the file re-probe/upsert (which carries the language fix) still uses the full timeout, so the rescan's actual work is unaffected.

## [0.9.63] — 2026-07-19

### Fixed
- **"Refresh metadata" (heuristic → API) no longer aborts on the first DB-lock and now completes.** A batch write that hit "database is locked" under write contention (conversions + a scan) propagated out and killed the entire refresh, leaving most heuristic rows — much of the TV library — never upgraded to API-sourced language. Batch writes now retry on a transient lock and defer only the failed batch instead of aborting the whole run.

## [0.9.62] — 2026-07-19

### Fixed
- **A stalled media mount can no longer freeze the whole app.** The conversion worker made synchronous `stat`/`getsize`/`exists` calls on media files directly on the asyncio event loop; when media lives on a slow/saturated network mount (CIFS/SMB/NFS), any one of those blocked the entire event loop for the duration of the stall — making the UI unresponsive, scan results fail to load, and conversions' DB writes back up into "database is locked". All media file I/O in the worker now runs off the event loop.

## [0.9.61] — 2026-07-19

### Fixed
- **Cancelling a bulk detection now still offers to remux the AVIs detected before the cancel.** The post-detect "remux to MKV to apply language" prompt was suppressed on cancel, silently stranding the titles whose language was already detected; it now appears whenever there are pending titles, cancelled or not.

## [0.9.60] — 2026-07-19

### Fixed
- **Language detection no longer records a language the file doesn't actually carry.** When the post-write verify probe failed (e.g. ffprobe stalling on busy storage), the write was assumed successful and the track left the Unknown-language filter while staying und on disk. The verify now retries and only commits the detected language when the tag is confirmed present; otherwise the track stays und/pending and gets retried.

## [0.9.59] — 2026-07-19

### Fixed
- **A conversion that fails on a transient "database is locked" now requeues instead of dying.** Under heavy concurrency (a rescan holding the write lock past the 60s timeout while conversions run), jobs were permanently failed; they now go back to pending and retry (bounded), so a lock storm no longer discards a running encode.
- **A single-folder rescan no longer runs full-library write sweeps.** The "restore converted flags" and duplicate-detection passes reset/reloaded the entire scan_results table under the write lock on every scan; they're now scoped to the walked paths (unchanged for a full scan), which stops a folder rescan from locking out running conversions.

## [0.9.58] — 2026-07-18

### Changed
- **Guaranteed (with tests) that force-re-encoding an already-h265 file queues as a Convert job, not a no-op "Remux."** Extracted the add-from-scan job-type decision into a pure, unit-tested function; behaviour is unchanged, but the forced-x265→convert case is now locked in against regression.

## [0.9.57] — 2026-07-18

### Fixed
- **Scheduled backups no longer fail with "cannot VACUUM - SQL statements in progress."** Backups used `VACUUM INTO`, which aborts whenever the database has active statements — under normal load (conversions + scans + a large queue) that is almost always, so every scheduled backup failed. Switched to SQLite's online backup API, which is built to copy a live, concurrently-written database.

## [0.9.56] — 2026-07-18

### Fixed
- **Audio/sub cleanup on an mkv now updates the database.** The post-remux reconcile only ran when the container changed (AVI→mkv); an mkv cleanup writes back to the same path, so it was skipped — leaving the removed und sub tracks in the record and the title stuck in the Unknown-language/cleanup filters. It now re-probes and rewrites tracks + flags in place after any audio remux.

## [0.9.55] — 2026-07-18

### Fixed
- **Fixed the v0.9.54 image build failure** — `addJobsFromScan`'s return type didn't declare `skipped_existing`, which `tsc -b` (the production build) rejected. No behaviour change; v0.9.54's fixes only reach a pullable image from this release on.

## [0.9.54] — 2026-07-18

### Fixed
- **.m4v/.m4a files now get the "Remux to MKV to apply language" button.** ffmpeg's ipod muxer can't write language tags to them in place, so they now take the same stream-copy remux-to-mkv path as AVI (the detected language is kept pending and applied by the remux) instead of showing a hint with no way to act on it.
- **"Remux to MKV" for a file already in the queue now says "Already in the queue" instead of "Nothing queued".** A language_remux that resolves the path but adds no job (duplicate already pending/running) is now reported honestly, and a missing scan row is logged.

## [0.9.53] — 2026-07-18

### Fixed
- **Image-subtitle detection no longer wastes minutes retrying a PGS track pgsrip can't decode.** When pgsrip reports "Error while trying to rip" (a hard decode failure), the second language pass and the full-track re-extraction fail identically — so detection now stops after the first failure instead of running all four passes.

## [0.9.52] — 2026-07-18

### Fixed
- **AVI "Remux to MKV to apply language" no longer says "Nothing queued".** The remux was being run through the video-conversion filters (min file size, min/max bitrate) and skip rules, which dropped files that fell outside those bounds. A stream-copy tag fix has no conversion cost, so those gates no longer apply to it.

## [0.9.51] — 2026-07-18

### Fixed
- **Detection no longer silently fails on .m4v (and other taggable files whose in-place write fails).** It detected the language but, because .m4v isn't "untaggable", reverted to und with no hint when the ipod-muxer remux failed. Now any failed write keeps the detected language as pending — showing the "detected → convert to MKV to apply" hint and offering it in the post-detect remux dialog.

## [0.9.50] — 2026-07-18

### Fixed
- **Track keep/remove checkboxes in the file detail work again.** v0.9.45 made the detail render freshly-fetched tracks, but the checkbox toggle only updated the scanner cache the view no longer reads — so it looked frozen. The toggle now flips the displayed tracks too (and still persists).

## [0.9.49] — 2026-07-16

### Fixed
- **Setting/detecting a language on mkvs with a `LANGUAGE` SimpleTag now sticks.** mkvpropedit edits the track-header language, but some files carry a track `LANGUAGE` SimpleTag that overrides it for ffmpeg/Plex — so the change didn't show (and detection reverted to und with no reason). When the in-place edit doesn't verify, it now falls back to an ffmpeg `-c copy` remux whose `-metadata` rewrites the effective language. Re-run detection to fix affected files.

## [0.9.48] — 2026-07-16

### Fixed
- **Setting a language on some mkv files silently didn't stick.** mkvpropedit set the legacy `language` element, but those files carry a `language-ietf` (BCP-47) element that overrides it, so ffprobe/players still read und (mkvpropedit reported success; the tag verify caught it). The write now also deletes `language-ietf`, making the language authoritative — fixes both manual override and auto-detection on affected files.

## [0.9.47] — 2026-07-16

### Fixed
- **A manual language set is never silently lost.** If the in-place write didn't stick (untaggable AVI, an mp4 the muxer won't tag, an mkvpropedit hiccup), the choice is now remembered and applied via the Remux/Convert-to-MKV flow instead of reverting to und while claiming "Language set". The toast now reflects the real outcome.
- Manual language picker is sorted alphabetically.

## [0.9.46] — 2026-07-16

### Fixed
- **Every track detection can't resolve now gets a reason.** The audio path left the note empty when detection *errored* (vs. low-confidence), so those tracks showed a bare und; errors are now captured ("audio detection error: …") and both audio/subtitle paths fall back to a generic reason. Re-run detection to populate it.

## [0.9.45] — 2026-07-16

### Fixed
- **The per-track detection reason now shows in the file detail.** The detail reused the (possibly stale) tracks passed in from the list instead of refetching, and a notes-only detection run (nothing resolved) didn't update the view — so `detect_note` never appeared. It now always refetches fresh tracks and applies detect results even when no language changed.

## [0.9.44] — 2026-07-16

### Added
- **Tracks that detection couldn't resolve now show why**, next to the und track — e.g. `eng 49% — below 0.60 threshold`, `no text in subtitle`, `detected "nn" — no ISO-639-2 code`, `audio detection timed out`. Pairs with the manual override (pencil) so you can see the reason and set the language yourself.

## [0.9.43] — 2026-07-16

### Added
- **Manually set a track's language** (for tracks detection can't resolve). A pencil icon on each audio/subtitle track opens a language picker; saving writes the tag in place for mkv/mp4, or — for untaggable containers (AVI) — stores it to apply via the Remux-to-MKV flow. External sidecar subs are renamed.

## [0.9.42] — 2026-07-16

### Fixed
- **The post-detection "remux to apply language" dialog is no longer missed when you navigate away during a bulk detect.** The finished batch result is kept server-side, so the dialog is offered once when you return (then acknowledged so it doesn't repeat).

## [0.9.41] — 2026-07-16

### Fixed
- **Retrying a failed "apply language" remux no longer turns into a re-encode.** A failed audio job was escalated to a full convert on retry (right for a cleanup follow-up on a source that needs conversion, wrong for a pure remux). Escalation now only applies when the job actually removes tracks; a pure remux retries as a remux.

## [0.9.40] — 2026-07-16

### Fixed
- **Remux to MKV no longer fails (ffmpeg 234) on AVIs with missing timestamps.** Many AVIs carry packets with no presentation timestamps, which matroska rejects on stream copy ("Can't write packet with unknown timestamp"). The remux now passes `-fflags +genpts` to generate them.

## [0.9.39] — 2026-07-16

### Fixed
- **After a remux applies a language, the title updates instead of lingering as the original AVI.** The audio/remux job left `scan_results` pointing at the now-deleted `.avi` (still `und`), so the title stayed in the Unknown-language filter and the completed job showed the old name. It now re-points the row to the `.mkv`, re-probes (language applied → flag cleared → leaves the filter), the completed job shows the `.mkv` name, and the report notes the language that was applied.

## [0.9.38] — 2026-07-16

### Fixed
- **"Remux to apply language" no longer no-ops on AVIs.** The audio job only remuxed when tracks were being removed, so a pure language-fix (no track change) did nothing and the file stayed und. It now also remuxes when there's a detected language to stamp. The queue badge for these jobs reads **Remux** (no misleading encoder-settings badge) and the progress step shows "applying language."

## [0.9.37] — 2026-07-16

### Added
- **"Apply detected language" for untaggable files and discs.** Bulk detection now ends with a dialog offering to remux the detected AVIs to mkv (stream copy — applies the language, no re-encode/size increase) in one click; there's a per-title "Remux / Convert to MKV (apply language)" button and a per-track "X detected → convert to MKV to apply" hint. Flat files go through a size-safe remux; discs route to a full conversion (language stamped during the encode).

## [0.9.36] — 2026-07-16

### Added
- **Remux to MKV now stamps the detected language.** A stream-copy remux (no re-encode) applies a language detected for an untaggable source (AVI etc.) onto the mkv output — the size-safe way to fix these, since re-encoding old SD files often produced a *larger* file that got discarded. (Backend; the per-title remux action + post-detect dialog follow.)

## [0.9.35] — 2026-07-16

### Added
- **Languages detected for untaggable containers (AVI etc.) are now remembered and applied when the file is converted to mkv.** Detection stores the result on the track (leaving it `und` on disk, so the title stays in the Unknown-language filter until converted); converting stamps the stored language onto the output — no re-detection. (Backend; the per-track hint and post-bulk "convert to apply" dialog follow.)

## [0.9.34] — 2026-07-16

### Fixed
- **Bulk language detection now processes titles in the on-screen order** — the poster grid / file tree's current sort and direction — instead of scan order. The UI sends folders in display order and the backend preserves it (files within a folder stay alphabetical). Supersedes v0.9.33's plain alphabetical sort, which ignored the view's chosen sort.

## [0.9.33] — 2026-07-16

### Fixed
- **Bulk language detection now processes titles in alphabetical order.** It followed DB rowid (scan) order, which drifts from alphabetical after multi-pass scans and made ignored/foreign titles look like they were left for last; the batch is now sorted by path.

## [0.9.32] — 2026-07-16

### Fixed
- **The UI no longer freezes for tens of seconds while a conversion finishes.** Disposing of the original file (send-to-trash, backup move, disc rmtree) ran synchronously on the event loop, so a multi-GB cross-filesystem copy blocked every API request until it completed. Those file operations now run off the loop.

## [0.9.31] — 2026-07-16

### Changed
- **Ignored titles now show in the Audio-cleanup and Subtitle-cleanup filters** (matching Unknown-language) — an ignore rule means "don't convert", not "don't tidy tracks". The conversion filters (Needs conversion, high/low bitrate) still exclude ignored.

## [0.9.30] — 2026-07-16

### Fixed
- **Scans no longer look frozen on the last file of each directory.** The parallel ffprobe pre-pass fills the progress bar, then a serial classify + DB-write pass ran with no feedback — freezing the UI on the last probed file for minutes on large directories. That pass now reports a "Reading track metadata: X/Y" phase so the count and current file keep moving.

## [0.9.29] — 2026-07-16

### Fixed
- **"Update available" no longer appears when you're running a newer version than the latest published Release.** The check used string inequality, so a lagging or failed Release-notes job (latest < current) prompted a phantom "downgrade"; it now uses a semver comparison and flags an update only when the latest release is genuinely newer.

## [0.9.28] — 2026-07-16

### Fixed
- **Multi-directory scans no longer look stuck between directories.** Each directory's `os.walk` (disk spin-up + tree walk) emitted no progress, freezing the UI on the previous directory's last file — now it shows "Discovering files in <dir>…" at the start of every directory.
- **A scan no longer signals completion after each directory.** `scan_directory` emitted a terminal `done` per directory (not just at the end), prematurely flipping the UI to idle mid-scan; it now emits a non-terminal update and the single terminal `done` comes from the worker after all directories finish.

## [0.9.27] — 2026-07-16

### Fixed
- **The Scan button no longer reverts to "Scan" during the initial file-discovery phase** (a scan walks every configured path before emitting progress — minutes on spun-down disks — so the UI had no signal and looked like it failed, inviting repeat clicks). It now shows "Discovering files…" immediately and derives its state from a polled backend scan status, staying "Scanning…" throughout.

## [0.9.26] — 2026-07-16

### Fixed
- **Detection no longer drops a title from the Unknown-language filter unless the tag actually landed in the file.** It now verifies the language is present on disk before clearing the flag — containers with no per-track language field (AVI, MPG, WMV, …) copy fine but silently drop the tag, so they'd leave the filter while the file and Plex stayed `und`. They now stay flagged (fix them by converting to mkv).
- **The Unknown-language filter now includes ignored titles** — an ignore rule means "don't convert", not "hide that the audio is untagged"; bulk detection reaches them too.

### Changed
- **Bulk detection fires one deduped full Plex section refresh per affected library** instead of a folder-scoped scan per file, so freshly-tagged files reliably stop showing `und` in Plex.
- Skip the (multi-GB) `-c copy` remux for containers that can't store per-track language instead of copying a temp only to discard it.

## [0.9.25] — 2026-07-16

### Fixed
- **Converted titles with `und` tracks wrongly disappeared from the Unknown-language filter.** The post-conversion update rewrote the track JSON but never recomputed `has_und_tracks_flag`, so a converted file whose output still had `und` tracks kept a stale flag and vanished from the filter (still `und` in the file/Plex). Now recomputed on conversion, plus a one-time startup re-sync that corrects the flag against the stored tracks for every existing row.

## [0.9.24] — 2026-07-16

### Added
- **Bulk language detection now has a persistent progress indicator and a Cancel button.** The batch runs server-side as a background job with live `N/total` progress that survives navigating away and back (previously the spinner vanished on navigation or during large runs), plus a Cancel that stops after the current file.

## [0.9.23] — 2026-07-16

### Fixed
- **Embedded VobSub OCR now works.** mkvextract writes the `.idx` `palette:` line with a bare `,` (no space) after every 4th colour, which subtile-ocr's strict parser rejected ("error during palette parsing" → exit 1 → track stayed `und`). The `.idx` palette is now normalized to a uniform `, ` before OCR. Also surface subtile-ocr's stderr on failure instead of just "exit status 1."

## [0.9.22] — 2026-07-14

### Fixed
- **PGS subtitle OCR that pgsrip aborted on now works.** pgsrip 0.1.11 crashes with `int('', 16)` on an empty byte read (a truncated/padded trailing segment in a `.sup`), which aborted the whole rip and discarded the valid subtitles — surfacing only as a misleading "no text." Patched pgsrip's `from_hex` to be empty-safe so parsing finishes on the good segments, and the real pgsrip error is now logged instead of "no text."

## [0.9.21] — 2026-07-14

### Fixed
- **Audio detection runs in a killable subprocess so it can't hang the app.** v0.9.19's timeout let a wedged whisper transcribe keep running in an un-cancellable thread; across a batch these piled up, pegged every core, and starved the event loop (the app went fully unresponsive — proven by health-checks that never returned). Detection now runs in a subprocess that's **killed** on timeout, freeing the CPU. **Trade-off:** the model is loaded per detection, so bulk runs with `base`/`small` are slower — use `tiny` for large batches, or accept the cost.

## [0.9.20] — 2026-07-14

### Changed
- **The detect button follows your selection.** It now reads **"Detect selected (N)"** when titles are selected (detecting just those) and **"Detect all unknown (N)"** when nothing is selected. Previously the per-selection detect action was a separate, easy-to-miss button in the bulk toolbar; that's been consolidated into the one prominent button.

## [0.9.19] — 2026-07-14

### Fixed
- **Audio detection can no longer hang the whole app.** A specific track wedged whisper's transcribe, which (defaulting to all CPU cores) starved the event loop until a manual restart. Now: whisper's CPU threads are capped (leaving cores for the app), each transcribe is bounded by a timeout that abandons the track instead of retrying more windows, and the clip-extract ffmpeg is killed on timeout instead of orphaned. A pathological track is skipped (stays `und`) and the app stays responsive.

## [0.9.18] — 2026-07-14

### Added
- **Language-detection tuning in Settings → Video.** The audio detection model (tiny/base/small) and the audio/subtitle confidence thresholds are now UI settings instead of env-only. Defaults unchanged (tiny / 0.6 / 0.7); the model reloads live on change (no restart). The `SHRINKERR_*` env vars still work and override the UI values.

## [0.9.17] — 2026-07-14

### Fixed
- **On-demand detect no longer skips subtitles it can actually detect.** `probe_file` detects `und` text subs inline and fills in the language; `detect_languages` then only acted on tracks still `und` in that result, so any sub `probe_file` resolved was silently skipped — never saved to the DB or written to the file, with no log. Detect now probes with inline detection off (`detect_und_subs=False`) so it detects, persists, and writes the tag itself.

## [0.9.16] — 2026-07-14

### Fixed
- **Text-sub extraction no longer times out on large files.** v0.9.15 dropped the extraction time cap, so ffmpeg demuxed the whole multi-GB file and blew the 15s timeout → empty → `und`. Restored a 30-min cap (covers dialogue start; longer than v0.8.1's 10 min) and raised the timeout to 60s.

### Added
- **Configurable Whisper model** via `SHRINKERR_WHISPER_MODEL` (default `tiny`). `tiny` is under-confident on non-English speech (Nordic tracks land ~0.5–0.58, just under the 0.6 gate); set `base`/`small` for better accuracy. Threshold remains tunable via `SHRINKERR_LANG_DETECT_AUDIO_MIN`.

## [0.9.15] — 2026-07-14

### Fixed
- **Correctly-detected languages no longer dropped for a missing mapping.** The ISO 639-1→639-2 table only had ~50 common languages, so detections like `nn` (Nynorsk) were discarded. Expanded to faster-whisper's full set, with a babelfish fallback for anything else.
- **More languages recognized from track titles.** Added ~45 languages (Wolof, Swahili, Tamil, Welsh, …) to title detection — fixes `und` tracks whose title named a language the map didn't cover.
- **Forced subtitles with late dialogue now detect.** Embedded text-sub extraction no longer caps at the first 10 minutes, so a forced sub whose lines start later isn't extracted empty.

## [0.9.14] — 2026-07-14

### Changed
- **Language detection now logs why a track stays `und`.** Detection is fail-open, so failures (below-confidence guess, empty text/OCR extraction, silent `mkvextract`/`ffmpeg` errors) previously left a track `und` with no explanation. Each of those now logs a concise `[LANG-DETECT]`/`[IMG-OCR]` reason (with the confidence value, char/OCR counts, or subprocess stderr). Diagnostic only — no change to detection behavior.

## [0.9.13] — 2026-07-14

### Changed
- **PGS subtitle OCR samples the track instead of OCR'ing the whole movie.** pgsrip OCRs every image, so a full Blu-ray PGS track took 10+ minutes when language detection only needs a few dozen lines. It now OCRs the first 20 minutes (`SHRINKERR_PGS_SAMPLE_SECONDS`, 0 to disable) and falls back to the full track only if the sample has no text (sparse/forced subs). Extraction uses ffmpeg's `sup` muxer with an mkvextract fallback.

## [0.9.12] — 2026-07-14

### Fixed
- **"Detect all unknown" now covers the whole filter, not just loaded cards.** The count came from files whose tracks were loaded in the browser (expanded cards), so it showed e.g. `(8)` against a 1,440-item filter. It now runs across every title in the active Unknown-language filter — count and action match what you see — with a confirmation first (a large filter with image subs can take a while).

## [0.9.11] — 2026-07-14

### Added
- **Language detection for external VobSub subtitles (`.idx`/`.sub`).** External detection previously only read text sidecars; an external VobSub pair stayed `und`. It's now OCR'd (subtile-ocr) like embedded VobSub, and the detected language is written back by renaming both `.idx` and `.sub` together. (VobSub is a two-file format — the `.idx` correctly represents the pair; the `.sub` is its data partner, not a separate track.)

## [0.9.10] — 2026-07-14

### Added
- **Language detection reads the track title.** A language named in a track's title ("Traditional Chinese", "Romanian", "English SDH") is now used directly, tried before content/OCR detection. Fixes `und` forced/SDH subtitles that carry too little text for langdetect but name the language in their title. Applies to audio and subtitle tracks.

## [0.9.9] — 2026-07-14

### Fixed
- **VobSub OCR tool (`subtile-ocr`) now actually builds into the NVENC image.** v0.9.8 built it with Ubuntu 24.04's apt `cargo` (1.75), but the crate's deps need Rust edition 2024 (Cargo ≥ 1.85), so it silently failed the guarded build and VobSub stayed unavailable. Now built via a rustup stable toolchain, installed and purged within the same layer so the image stays lean.

## [0.9.8] — 2026-07-13

### Fixed
- **VobSub (DVD, `dvd_subtitle`) subtitle OCR now actually works.** It was routed through `pgsrip`, which is PGS/Blu-ray-only and rejected VobSub instantly (no OCR ran). VobSub now uses its own pipeline (`mkvextract` → `.idx`/`.sub` → `subtile-ocr`/tesseract, Latin-first then CJK/Cyrillic/Arabic), converging on the same detector + confidence gate as PGS. `subtile-ocr` is bundled in the NVENC images; on the portable/CPU images VobSub falls back to `und` (fail-open). PGS behavior is unchanged.

## [0.9.7] — 2026-07-13

### Added
- **Language detection for external (sidecar) subtitles.** `und` external `.srt`/`.ass` files are now detected too (they live next to the video, not in the container, so detection never touched them before). The sidecar is renamed to embed the ISO-639-2 code (`Movie.srt` → `Movie.eng.srt`), which is how media servers read the language. Also fixes a latent bug where re-persisting detection results could drop external subs from a file's track list.

## [0.9.6] — 2026-07-13

### Added
- **Bulk "Detect languages" action on the scanner selection.** Select titles (or Select all under the Unknown-language filter) and detect languages for their und tracks in one go. The old "Detect all unknown" button only worked on already-expanded files, so in the poster grid there was no way to bulk-detect; the new action passes the selection to the backend, which expands folder selections to their und-track files server-side.

## [0.9.5] — 2026-07-13

### Fixed
- **Tooltips on the poster-grid detail icons.** The v0.9.1 tooltip pass only covered the file-tree view; the expanded poster-card panel's converted / ignore / remove-from-list / move-to-trash (and unignore) icons still had none. Added the same hover labels there.

## [0.9.4] — 2026-07-13

### Fixed
- **Converted disc titles no longer show a disc badge or the wrong name.** When a Blu-ray/DVD folder was converted to a single .mkv, the post-conversion handler repointed the disc row at the .mkv but never cleared `disc_type` — so the title kept a "Blu-ray disc folder" badge and displayed the category dir ("Movies2") instead of the movie name. Now cleared on conversion, hardened the display-name logic to only treat real marker files as discs, and added a one-time backfill for already-converted titles.

## [0.9.3] — 2026-07-13

### Fixed
- **Unknown-language filter now covers the whole library.** `has_und_tracks_flag` was only set at scan time, so the filter counted just the handful of re-scanned files (~1 instead of thousands). Added a one-time startup backfill that recomputes the flag from stored track metadata — no full re-scan needed.
- **Clicking a title in the Unknown-language filter no longer shows "No files found."** The file enricher wasn't populating `has_und_tracks`, so the file-level matcher never matched; the tree view also wrongly dropped und-only files from Audio cleanup. Both fixed.
- **Moved the "Unknown language" filter chip out of the Audio group** (it covers audio *and* subtitles) to sit beside Subtitle cleanup.

## [0.9.2] — 2026-07-13

### Changed
- **Batch language detection coalesces Plex refreshes by folder.** "Detect all unknown" used to fire one Plex folder refresh per file; it now suppresses the per-file notify and refreshes each unique parent folder once, so a season of episodes triggers a single refresh instead of one per episode.

## [0.9.1] — 2026-07-13

### Added
- **Live progress for image-sub OCR detection.** The on-demand "Detect languages" action now streams coarse stages over websocket ("Extracting subtitle track N…", "OCR (Latin)…", "OCR (CJK/Cyrillic/Arabic)…") so the minutes-long PGS/VobSub OCR shows what it's doing instead of a silent wait.
- **Dedicated "Unknown language" filter** in the scanner, listing titles with any `und` audio or subtitle track (separate from the audio-cleanup filter), with a count.
- **Plex notified after a track-language change.** When detection writes corrected language tags to a file, Shrinkerr triggers a Plex library refresh for that item so Plex re-reads them. Gated on the default-on `plex_notify_on_lang_change` setting; reuses the existing rename/rescan path; fail-open.
- **Tooltips on the title-detail icon buttons** (codec badge, converted indicator, ignore, remove-from-list, move-to-trash) — each now explains what it does on hover.

## [0.9.0] — 2026-07-13

### Added
- **Language detection for image-based subtitles (PGS/VobSub) via OCR.** On-demand "Detect languages" now handles `und` PGS (Blu-ray) and VobSub (DVD) subtitles: the track is extracted with mkvextract and OCR'd with pgsrip (tesseract). Multi-script without a separate detection step — OCR runs first with the Latin (`eng`) model (clean and fast for the common case); if the result can't be identified, it re-OCRs with the CJK/Cyrillic/Arabic packs. The recognized text feeds the existing language detector, and a detected language is written to the file via the v0.8.3 mkvpropedit path, same as text subs. Confidence-gated and fail-open (bad OCR leaves the track `und`, never mistags). **On-demand only** — not at scan, not before conversion (OCR is slow). Adds tesseract-ocr + language packs + pgsrip to the images. Verified end-to-end on a real Blu-ray PGS sub (Italian → `ita`).

## [0.8.4] — 2026-07-13

### Changed
- **Audio language detection samples multiple positions.** A single 30s window at 33% into a track could land on music/action/silence and yield a low-confidence guess that failed the gate (observed: a 5.1 track returning `pt@0.40`, left `und` even though it has speech elsewhere). Detection now tries several spread-out windows (33%/55%/15%/72%) and takes the most confident, short-circuiting as soon as one clears the threshold — so clear tracks still cost a single sample while weak-first-window tracks get detected from a better window. Applies to on-demand and pre-conversion audio detection.

## [0.8.3] — 2026-07-13

### Added
- **Detected languages are now written back to the file, not just Shrinkerr's DB.** Clicking "Detect languages" (and the batch action) now also tags the file's tracks so the fix is real on disk without a re-encode — for the "just fix the unknown tracks" case. mkv files are edited in place via `mkvpropedit` (instant, no rewrite, no disk churn even on huge files); other containers fall back to an ffmpeg `-c copy` remux with atomic replace. Only tracks upgraded from `und` are written; already-tagged tracks are left alone. Fail-open — if the file write fails, the original is preserved and the DB detection is retained. Adds `mkvtoolnix` to the images.

## [0.8.2] — 2026-07-13

### Added
- **Charset detection for legacy non-Unicode subtitles.** Subtitles in GB2312/GBK/Big5 (Chinese), Shift-JIS (Japanese), EUC-KR (Korean), or Windows-1252/Latin-1 were being blind-decoded as Latin-1 — turning CJK double-byte text into mojibake that language detection couldn't read, leaving the track `und`. Now uses charset-normalizer to detect the real encoding before decoding, so these subs detect correctly (e.g. a GB2312 Chinese sub → `chi`). langdetect's regional codes (`zh-cn`/`zh-tw`) are normalized to `chi`.

### Changed
- **Conversion shows a "Detecting language…" status step** while faster-whisper runs on und audio tracks, instead of a silent pause before the encode.
- **The "Auto-detect languages" setting now appears in both the audio and subtitle sections** (one shared setting, shown in both places).

## [0.8.1] — 2026-07-13

### Fixed
- **v0.8.0 language detection didn't work.** Two bugs: (1) `faster-whisper` imports `requests`, which wasn't installed, so the model never loaded and every audio detection returned instantly with nothing found — added `requests` to requirements. (2) Subtitle text extraction used ffmpeg's srt **decoder** (`-f srt`), which rejects non-UTF-8 subtitles (Windows-1252/Latin-1, common in older/non-English releases) with "Invalid UTF-8 in decoded subtitles text" and produced zero output, leaving the track `und`. Now extracts with `-c:s copy` (raw bytes, no decode) and decodes tolerantly in Python (utf-8 → cp1252 → latin-1). **Note:** the faster-whisper tiny model still downloads on first audio-detection use — needs outbound network + a writable `/app/data/models`.

## [0.8.0] — 2026-07-13

### Added
- **Language detection for unknown (`und`) tracks.** Text subtitles are detected at scan time via langdetect; audio tracks via a faster-whisper tiny language-ID model — on-demand (a "Detect languages" button per file + a "Detect all unknown" batch action) and automatically before conversion when the new default-on **Auto-detect languages for unknown tracks** setting is enabled. Detected languages are confidence-gated (leave `und` rather than guess wrong), applied with `language_source="detected"`, and written to converted output as `-metadata:s:a/s:N language=` tags for both disc and regular files. Titles with unknown tracks surface in the audio-cleanup filter. faster-whisper's tiny model (~75 MB) downloads on first audio-detection use into the data volume; CUDA-accelerated on NVENC images, CPU elsewhere. Detection is fail-open — a failure never blocks a scan or conversion. **Image-based subtitles (PGS/VobSub) are deferred to v0.8.1** (they need OCR).

## [0.7.34] — 2026-07-08

### Fixed
- **AppleDouble `._*` sidecars still crashed conversions on v0.7.33** for already-scanned files. v0.7.33 fixed detection for *new* scans, but external subs are merged from **stored** `scan_results.subtitle_tracks_json` — rows scanned earlier still carried the `._` paths, so `._*.srt` / `._*.idx` were still fed to ffmpeg (exit 183/234) with no re-scan. Now guarded at the point of use: the convert-time external-sub merge skips hidden/AppleDouble paths via a shared `is_hidden_sidecar` helper, covering every stale row. Also made the external-subtitle map optional (`{idx}:s?`) so a sidecar that opens but exposes no subtitle stream can't hard-fail the job.

## [0.7.33] — 2026-07-08

### Fixed
- **Conversion failed (exit 183) when a macOS AppleDouble `._*.srt` sat next to the video.** External-subtitle detection matched `._<name>.eng.srt` resource-fork companions (they share the `.srt` extension and carry the episode key), then fed them to ffmpeg as `-i` inputs → `Invalid data found when processing input`, killing the whole conversion. Detection now skips hidden / dotfile subtitle candidates, mirroring the scanner walk's existing `._`/dotfile filter.

## [0.7.32] — 2026-07-08

### Fixed
- **Watcher stuck on "Scan in progress, skipping cycle" with no scan actually running.** When a scan subprocess hangs (e.g. `os.walk` blocked on a dead/slow network mount), `proc.is_alive()` stays True forever, the async monitor never returns, and `_scan_task` never completes — so the watcher skips every cycle indefinitely and no new items get picked up. New `scan_is_actively_running()` helper detects a hung scan via a stale progress file (no update in `SHRINKERR_STALE_SCAN_MINUTES`, default 15), kills the stuck subprocess, and clears the task so the watcher resumes — no container restart needed. The manual Scan / Rescan-folder endpoints use the same check, so hitting "Scan" also recovers.

## [0.7.31] — 2026-07-02

### Fixed
- **Conversion of a video-only source (no audio stream) failed with exit 234** (`Stream map '0:a' matches no streams`). Files with only video + subtitles — a video-only Blu-ray remux, or a sample clip — hit the default `-map 0:a` which ffmpeg treats as fatal when nothing matches. Changed to `-map 0:a?` (optional map) in both the main convert path and the subtitle-prestrip pass.

## [0.7.30] — 2026-06-28

### Fixed
- **Disc conversions left subtitle tracks tagged `und`** — the subtitle half of the v0.7.29 audio fix. The `bluray:` / `concat:` protocol strips embedded-subtitle language tags too, and the detected language was being dropped before it reached the ffmpeg command anyway (`subtitle_streams` was built with only codec + index, no `language`). Now carries the detected language through and stamps `-metadata:s:s:N language=X` on disc-conversion output subtitles. Regular files unaffected (ffmpeg copies the container tag). und/empty skipped.

## [0.7.29] — 2026-06-28

### Fixed
- **Disc conversions left audio tracks tagged `und` even when the language was detected.** Shrinkerr's IFO/mpls/libbluray parsers detect disc audio languages at scan time, but the conversion never wrote them to the output — the `bluray:` / `concat:` input protocol strips per-stream language tags, so `-c:a copy` produced `und` audio. The converter now injects `-metadata:s:a:N language=X` from the detected languages for disc conversions (both the map-all path and the track-removal/reorder keep-list path). Regular files are unaffected — they still rely on ffmpeg copying the tag from the source container. und/empty detections are skipped rather than written as bogus tags.

## [0.7.28] — 2026-06-28

### Fixed
- **Audio-cleanup remux failed with `dimensions not set` / `Could not write header` (exit 234)** on files with PNG/MJPEG cover art. The remux command mapped video with `-map 0:v?` (all video streams), which sweeps in attached-pic cover-art streams that the matroska muxer can't write a header for. Changed to `-map 0:v:0?` (first real video stream only), matching what the convert path already does. Cover art is dropped from the remux output, same as the convert path's deliberate behavior.

## [0.7.27] — 2026-05-31

### Added
- **macOS native install documentation** (`docs/native-install-mac.md`). Docker on Mac runs Linux containers in a VM that can't reach Apple's VideoToolbox encoder — performance is roughly 1 fps for software x265 vs. 30–100 fps native with VideoToolbox. New page covers brew prereqs, Python venv setup, frontend build, a `custom_ffmpeg_flags` recipe to invoke `hevc_videotoolbox` until it's a first-class encoder option, launchd service file, and troubleshooting. README + installation.md + troubleshooting.md updated to point Mac users at the native path.

## [0.7.26] — 2026-05-31

### Changed
- **Per-subfolder belt now triggers on absolute row count instead of percentage.** v0.7.22–25's `>50% of subfolder missing` trigger was the wrong signal — it fires on any entirely-deleted folder regardless of size, so deleting a single show (100% of that subfolder gone) still tripped preservation. The belt should only catch **catastrophic loss** (mount unmounted, drive failed) — typically 1000+ files lost from one subfolder. Switching to `≥ SHRINKERR_BELT_MIN_SIZE rows lost in one cycle` (default 1000) lets multi-show deletes, bulk renames, and even full-show wipes (100-500 rows) clean up normally while preserving genuine mount-loss patterns. **Tunable via the existing `SHRINKERR_BELT_MIN_SIZE` env var; semantics changed from "min subfolder size to protect" to "min absolute row-loss to trigger".**

## [0.7.25] — 2026-05-31

### Fixed
- **Per-subfolder belt was over-protective on small folders.** v0.7.22/23 preserved rows whenever a subfolder lost >50% in one cycle — which correctly caught the 20K-file partial-mount loss, but also caught "deleted a movie folder with 1 file" (100% missing for that subfolder) and refused to clean those rows. v0.7.25 adds a `MIN_BELT_PROTECTED_SIZE` threshold (default 5, env-tunable via `SHRINKERR_BELT_MIN_SIZE`): the belt only fires for subfolders with at least 5 known rows. Below that, recovery is trivial (one rescan, handful of files) and cleanup proceeds normally. Catastrophic-loss protection unchanged for large folders.

## [0.7.24] — 2026-05-31

### Fixed
- **Downscaled output filenames now reflect the new resolution.** A 2160p→1080p conversion produced `…2160p UHD x265…` filenames because `get_output_path` (and the disc-equivalent `build_disc_output_filename`) only rewrote the codec tag — the resolution tag passed through unchanged. v0.7.24 adds `rename_resolution_in_filename` which rewrites `2160p` / `1080p` / `720p` / `576p` / `480p` (any pixel-suffix form) plus colloquial `4K` / `UHD` markers when the encoder is downscaling. `target_resolution` is now threaded through both the regular-file and disc-file output-path builders and matches the value actually fed to the encoder. `target_resolution="copy"` (no scaling) leaves the filename's resolution tag alone.

## [0.7.23] — 2026-05-31

### Fixed
- **Manual scans now have the same per-subfolder partial-mount protection as the watcher.** v0.7.22 added a per-subfolder >50%-stale belt to the watcher's auto-removal, but `_scan_worker_process`'s orphan cleanup (the cleanup that runs after a user-initiated scan) didn't have it — a manual scan while a nested mount was pending would still delete every row under the affected subfolder. v0.7.23 mirrors the belt to the scanner side with the same threshold and log shape. **Known trade-off:** legitimate bulk moves now leave stale rows at the old path until manually cleaned from the UI — biased toward not-losing-data given the partial-mount loss has recurred three times.

## [0.7.22] — 2026-05-31

### Fixed
- **Per-subfolder protection against partial-mount stale-row deletion.** v0.7.7 added a global >50% sanity belt that aborts stale-row removal when more than half the library would be flagged stale in one cycle — fixes the unmounted-media_dir case. But that belt misses when a single subfolder under a walked media_dir is the unmounted one: a delayed Synology nested mount under `/media/.../TV1` leaves TV1 empty during the walk, every TV1 row gets flagged stale, and if TV1 is <50% of the library the global belt doesn't trip. v0.7.22 adds a per-subfolder sanity belt: any immediate subdirectory of a walked media_dir losing >50% of its known rows in one cycle is preserved (treated as likely partial-mount). Trigger a manual rescan once the mount is back to refresh those rows.

## [0.7.21] — 2026-05-31

### Fixed
- **Retrying a failed combined-encode job now actually re-runs the convert.** When a combined convert+cleanup job's video re-encode got discarded (e.g. NVENC crash, or the encoded output was larger than the original), the queue spawned an audio-only follow-up to apply the track cleanup without re-encoding. If that follow-up failed and the user clicked "retry", the old code re-ran the same audio-only job — so the source stayed h264 even though the user expected a fresh h265 convert. v0.7.21 escalates type='audio' retries to type='combined' when the source's `scan_results.needs_conversion` flag is still set. Audio-only retries on already-h265 sources stay as-is (legitimate track-cleanup use case). The response now returns `{"escalated": "audio→combined"}` when the upgrade fires.

## [0.7.20] — 2026-05-31

### Fixed
- **Broken watcher tests cleanup.** The v0.7.5–v0.7.8 watcher backfill tests (added under "skip local testing") INSERT'd into `scan_results` with a `file_name` column that doesn't exist and omitted the NOT NULL `file_size` + `scan_timestamp` columns — every one of them raised `OperationalError` immediately. CI never ran pytest so the breakage was silent. All 14 INSERT sites in `backend/tests/test_watcher.py` now use the real schema (drop `file_name`, supply `file_size=0` + sentinel `scan_timestamp`). Full watcher suite (16 tests) and database/audio/converter suites (42 combined) now pass locally. No production code touched.

## [0.7.19] — 2026-05-21

### Fixed
- **"database is locked" failures under concurrent writes.** SQLite's `busy_timeout` is per-connection (defaults to 0 = fail immediately) and doesn't persist with the DB file like WAL does. An audit found 118 of 134 `aiosqlite.connect` call sites didn't set the PRAGMA — every one of those would error instantly the moment a concurrent writer held the transaction. v0.7.19 monkey-patches `aiosqlite.connect` at module load in `backend/database.py` so every new connection applies `PRAGMA busy_timeout=60000` automatically. One surgical change, zero call-site edits, fully backward-compatible. Locked down with three tests against the `await` and `async with` invocation patterns.

## [0.7.18] — 2026-05-21

### Fixed
- **Audio-cleanup / remux failed with `Subtitle codec 94213 is not supported`** on sources containing `mov_text` subtitles (codec 94213 = `AV_CODEC_ID_MOV_TEXT`, typically present when an mp4 was previously remuxed to mkv). The remux path used `-map 0:s?` + global `-c copy`, which Matroska's muxer rejects for mov_text. v0.7.18 probes subtitle codecs upfront and builds per-stream maps so mov_text/tx3g get `-c:s:N srt` (lossless for text content) while everything else still copies cleanly. Main convert path already had this logic — this brings the remux path to parity.

## [0.7.17] — 2026-05-21

### Changed
- **Reworded the corrupt-source-detected message** from "Output file suspiciously small (… bytes vs … bytes) — likely corrupt" to lead with the actual diagnosis: "Original file likely corrupt — conversion produced an unusably-small output (N MB from N.NN GB source). ffmpeg hit data corruption ffprobe doesn't catch upfront. Source row marked corrupt; original preserved." The OUTPUT is the symptom; the ORIGINAL is what's corrupt. Same trigger (v0.7.11's <5%-of-original safety check), same DB side-effects (`health_status` / `probe_status` set on the source row).

## [0.7.16] — 2026-05-21

### Changed
- **Re-queuing an already-converted file gives a clear message** instead of a cryptic "Failed to probe file". When a conversion job's source no longer exists — almost always because it was already converted (the HEVC output replaced the h264 original) and the job is a stale retry or a queue from a pre-conversion scan row — the worker now reports "Source file no longer exists — most likely already converted; rescan to refresh" rather than treating it as a probe failure.

## [0.7.15] — 2026-05-21

### Fixed
- **v0.7.14 broke conversions** with `name 'encode_start_time' is not defined`. The v0.7.14 refactor moved the encode run-loop into a nested `_run_encode` helper, which scoped `encode_start_time` inside it — but the post-encode stats path (encode_seconds / encode_time) reads it from the outer function. Hoisted it to the outer scope and marked it `nonlocal` in the helper, alongside `all_lines`. Added an AST scope check to the dev process to catch this leak class.

## [0.7.14] — 2026-05-21

### Fixed
- **NVENC conversions that crash mid-stream now auto-retry with software decode.** NVDEC silently falls back to CPU decode for frames it can't handle on-GPU (sources with "unknown" colour metadata, certain WEB-DLs), and that mid-stream CUDA→CPU switch ("hwaccel changed") breaks the `scale_cuda` filter graph with `Error reinitializing filters!` (exit 218) — no input flag prevents it (v0.7.12's `-noautoscale` didn't). v0.7.14 detects that specific failure on the NVDEC-native CUDA path and retries the encode once with software decode + NVENC (software decoders handle every mid-stream change; the GPU still encodes). The fast NVDEC path stays the default for the 99% of files that work. Adds CI tests asserting the rebuilt command's structure (no `scale_cuda` on the software path; `-noautoscale` correctly positioned as an output option).

## [0.7.13] — 2026-05-21

### Fixed
- **v0.7.12 broke all conversions** with `exit 234 / Error parsing options for input file … Invalid argument`. The `-noautoscale` flag added in v0.7.12 is an ffmpeg *output* option but was placed before `-i`, so ffmpeg rejected it as a misplaced input option. Moved it after all `-i` inputs (still scoped to the NVDEC-native CUDA path). The v0.7.12 mid-stream-crash fix now actually works.

## [0.7.12] — 2026-05-21

### Fixed
- **NVENC conversion crashed mid-stream on some x264 WEB-DLs** with `Error reinitializing filters! / Impossible to convert between the formats supported by the filter 'Parsed_scale_cuda_0' and the filter 'auto_scale_0'`. ffmpeg auto-inserts an `auto_scale_0` CPU filter to bridge a mid-stream parameter reconfiguration ("hwaccel changed"), but that filter can't accept CUDA frames from our explicit `scale_cuda`. The encode dies after gigabytes of successful output. v0.7.12 adds `-noautoscale` on the NVDEC-native CUDA path so the auto-scaler isn't inserted — our explicit `scale_cuda=format=...` already handles all format alignment the encoder needs. QSV/VAAPI/CPU paths unaffected.

## [0.7.11] — 2026-05-21

### Fixed
- **Files corrupt enough to fail conversion now get flagged as corrupt in the UI** instead of staying labeled healthy. ffprobe sees container headers + first-frames metadata, so a source with corrupt data mid-stream passes the scan-time probe and shows up with "Convert to x265 (est. save N GB)" — until the user tries, the conversion produces a suspiciously-small output (the existing fail-safe catches this and preserves the original), and the row stayed labeled as healthy so the user could try again. v0.7.11 propagates the diagnosis: when the "output too small" check fires, the source row's `health_status` + `probe_status` get set to `corrupt` and the failure details go into `health_errors_json`. UI flags it via the existing isCorrupt indicator on next refresh.

## [0.7.10] — 2026-05-21

### Changed
- **ISO scan rows now display the `.iso` filename** (e.g. `rz0u.iso`) instead of the movie folder name (e.g. `Elephant (2003) [tt0363589]`). Folder discs unchanged (still show the disc-root folder, since the marker basename is useless as a label). Disambiguates folders holding multiple ISOs and matches what the file is actually named on disk. Affects both the scanner write path (`_disc_display_name`) and the API enricher (`_disc_aware_file_name`); `file_name` is computed at API time so existing rows pick up the new label immediately on next page load.

## [0.7.9] — 2026-05-21

### Changed
- **Scanner runs ffprobe in parallel** (default 4 concurrent). Pre-v0.7.9 scans were serial — a 120K-file library took ~12 h on a NUC because every ffprobe runs at ~300 ms. v0.7.9 pre-probes files in `asyncio.Semaphore`-bounded chunks, then runs the existing serial classify+emit loop with cached probe results. ~4× speedup on cold scans, no new DB-write contention with concurrent queue workers (probes are subprocess I/O only; writes still flow through the single-writer batched path). Tune via `SHRINKERR_SCAN_CONCURRENCY` (env var, default 4); set to 1 to restore serial behavior.

## [0.7.8] — 2026-05-21

### Fixed
- **v0.6.5 folder-disc backfill silently matched zero rows** (same JSON LIKE bug v0.7.5 had for BD ISOs, fixed in v0.7.6). New `_backfill_disc_languages_v078` runs the equivalent sweep for folder discs with the corrected selector and a fresh idempotency flag so existing installs re-run.
- **Stale corrupt markers persisted after a successful disc re-probe.** The `_clear_stale_disc_health_status` helper only cleared `health_status`, but the UI's `isCorrupt` is `probe_status === 'corrupt' || health_status === 'corrupt'`, so a probe that cleared `health_status` left the "ffprobe couldn't read a video stream" banner showing whenever `probe_status` was also stuck. Helper now resets `probe_status` (to `'ok'`) and `health_errors_json` alongside `health_status` in one statement; v0.7.8 backfill calls the helper on every successful row update.

## [0.7.7] — 2026-05-21

### Fixed
- **Watcher hard-DELETEd rows under temporarily-unmounted media volumes.** The watcher's stale-row pass computed `stale = known_paths - disk_files` across all configured media_dirs as one set. When one media_dir was missing from disk (e.g. running a docker-compose with a subset of volumes for RC testing), every row under it was flagged stale and deleted — recoverable only by a full rescan. v0.7.7 scopes the stale set to media_dirs that exist on disk this cycle, matching the scanner's existing `completed_paths` rule. Adds a sanity belt that aborts stale-removal if >50% of walked-dir rows would be deleted in one cycle. Loudly logs both events.

## [0.7.6] — 2026-05-21

### Fixed
- **v0.7.5 BD ISO backfill silently matched zero rows.** The selector used a SQL `LIKE '%"language":"und"%'` clause (no spaces) but `json.dumps()` defaults to `(', ', ': ')` separators, so production rows always store `"language": "und"` with a space after the colon. The sweep ran on every fresh install, pulled zero candidates, set the idempotency flag, and exited — no log line, no error, no update. v0.7.6 drops the SQL JSON LIKE clause entirely and does all language-shape filtering in Python where the parse is correct regardless of separator style. A new flag name (`iso_lang_backfilled_v076`) re-runs the sweep on installs that already had the broken v0.7.5 flag set. Adds a regression test that constructs fixtures via the production `json.dumps` serializer so this class of bug can't slip past again.

## [0.7.5] — 2026-05-21

### Added
- **One-shot startup backfill for BD ISO language metadata.** v0.7.4 added the libbluray ctypes path that finally extracts languages from UDF-only BD ISOs, but existing scan_results rows that pre-dated the fix kept their stale `und` track tags — users would have had to manually delete each affected row and let it re-discover. v0.7.5 sweeps those rows on first watcher cycle after upgrade: BD ISO rows with all-und (or empty) `audio_tracks_json` are re-probed, re-classified, and written back in-place. DVD ISOs and folder discs are unaffected (their pre-v0.7.4 path already worked); partial-coverage rows (e.g. `[eng, und]`) are left alone per scope. Idempotent via the `iso_lang_backfilled_v075` settings flag. Silent log-only signal (`[WATCHER] v0.7.5 backfill: …`).

## [0.7.4] — 2026-05-21

### Added
- **Language metadata for UDF-only Blu-ray ISOs** (closes v0.7.3's known limitation). bsdtar/libarchive 3.7.2 silently returns empty on UDF 2.50+ BD ISOs, so v0.7.1's fallback didn't actually help the discs it was added for. v0.7.4 adds a tier-3 fallback using libbluray directly via Python ctypes — the same library ffmpeg already uses for `bluray:` protocol encoding, so we know it can read these ISOs. Opens the ISO with `bd_open`, walks titles → clips → streams, reads per-track `lang[4]` from `BLURAY_STREAM_INFO`. ISO 639-2 codes normalized T→B form (`fra`→`fre`, `deu`→`ger`, etc.) to match the rest of the codebase. Adds `libbluray-bin` to both Dockerfiles. Verified against Elephant (2003) UDF-only BD ISO: `audio: [fre, eng]`, `subtitle: [fre, fre]`.

## [0.7.3] — 2026-05-21

### Fixed
- ISO disc rows showed the media_dir name (e.g. `Movies2`) instead of the movie-folder name in the scanner UI. v0.7.2 fixed `_disc_display_name` in the scanner/watcher write paths, but `file_name` is computed on-the-fly by `backend/routes/scan.py:_disc_aware_file_name` (the API enricher) and isn't stored in `scan_results`. The enricher used `parts[-3]` for all disc types, which for ISO inputs (`file_path` IS the .iso) points one level too high. Now branches on `.iso` suffix → uses `parts[-2]`.

### Known limitations
- **UDF-only Blu-ray ISO language metadata.** v0.7.1 added a bsdtar (libarchive) fallback for ISOs pycdlib can't open. Real-world testing showed libarchive 3.7.2 still can't list contents of some UDF 2.50/2.60 BD ISOs (returns empty). For those discs, language metadata falls back to `und` and the user manually selects tracks. The encoding path works fine via ffmpeg's `bluray:` protocol (libbluray reads these ISOs cleanly). v0.7.4 candidate: use `libbluray-bin` tools (`bd_info`, `mpls_dump`) which share the same libbluray that already works for encoding.

## [0.7.2] — 2026-05-21

### Fixed
- ISO disc rows showed the media_dir name (e.g. `Movies2`) instead of the movie-folder name in the scanner UI, and reported the **main-title bytes** (~19 GB) instead of the **ISO file's actual bytes** (~30 GB) for size. Two bugs from v0.7.0's ISO-folder handling: (1) `display_name` used `parent.parent.name` unconditionally, which for ISO inputs (where `file_path` IS the .iso file) points one level too high; (2) the `file_size` patch in `probe_file` only fired for folder discs via `_disc_total_size`, so ISO rows kept ffprobe's `format.size` which only counts the main title libbluray surfaces. New `_disc_display_name` helper handles both folder and ISO cases; `probe_file` now also stats the ISO file directly for accurate on-disk size.

## [0.7.1] — 2026-05-21

### Added
- **Language metadata for UDF-only Blu-ray ISOs.** Some BD ISOs ship without an ISO 9660 layer (BD-Video spec doesn't require one), which pycdlib rejects with "Valid ISO9660 filesystems must have at least one PVD". v0.7.1 adds `libarchive-tools` (`bsdtar`) to the image and a bsdtar-based fallback for sidecar extraction: when pycdlib can't open an ISO, the parsers enumerate `/BDMV/PLAYLIST/*.mpls` (or `/VIDEO_TS/VTS_NN_*.VOB`) via bsdtar, extract the relevant bytes, and feed them to the existing `_parse_bdmv_mpls_bytes` / `_parse_dvd_ifo_bytes` parsers. Real-world BD ISOs (UDF 2.50/2.60) now produce real language codes instead of `und`. DVD ISOs continue using the fast pycdlib path.

### Fixed
- Disc rows inherited stale `health_status='corrupt'` after re-discovery. When a previous conversion's post-source-handling deleted `VIDEO_TS/` or `BDMV/`, a concurrent health check would mark the row corrupt; restoring the source folder later caused the watcher to re-INSERT the row with the stale flag still attached. Scanner and watcher now explicitly clear `health_status` on successful disc re-probe (`disc_type IS NOT NULL` only — non-disc rows untouched, file-level health checks unaffected).

## [0.7.0] — 2026-05-21

### Added
- **DVD and Blu-ray ISO file support.** `.iso` files containing VIDEO_TS or BDMV structures are now first-class scan items alongside the v0.6.x unpacked folder support. ffmpeg reads the ISO directly via `-f dvdvideo -i /path.iso` (DVD) or `bluray:/path.iso` (BD) — no kernel mount, no extraction, no Dockerfile changes. Output MKV lands in the ISO's parent folder (or alongside the ISO when it's loose at a media_dir root), with the same scene-style naming + metadata-ID strip applied as folder discs. Post-conversion source-handling unlinks / trashes / backs-up the ISO file per the existing setting. Non-video ISOs (Linux installers, games) are silently ignored. **Limitation:** DVD ISO language metadata is fully extracted via pycdlib + IFO parser; BD ISO language metadata works for ISOs that carry an ISO 9660 + UDF layer but falls back to `und` for UDF-only BD ISOs (a known pycdlib limitation — Blu-Ray-spec doesn't require ISO 9660). The disc still converts correctly; the user just manually selects which audio/subtitle tracks to keep. Classification falls back to ffmpeg's `bluray:` protocol for UDF-only ISOs so they're correctly identified as BDs.

## [0.6.8] — 2026-05-21

### Fixed
- Disc conversion output filenames inherited the parent folder's metadata-ID tags — e.g. `Elephant (2003) [tt0363589] 1080p Bluray EAC3 5.1 h265.mkv` instead of the convention `Elephant (2003) 1080p Bluray EAC3 5.1 h265.mkv`. IDs belong on FOLDERS (for *arr cataloguing) but not duplicated into the file name. `build_disc_output_filename` now strips `[tt...]`, `[imdb-...]`, `[tmdb-...]`, `[tvdb-...]`, and `{tmdb-...}` / `{tvdb-...}` forms from the filename token while leaving the folder structure unchanged. Folders that don't carry an ID tag are unaffected.

## [0.6.7] — 2026-05-21

### Fixed
- Estimated savings shown in the file-detail panel (e.g. "Convert to x265 10-bit (est. save ~8.4 GB)") used a stale 0.30 reduction default while the queue-estimate modal used a CQ-calibrated empirical curve — producing wildly different numbers for the same file. Both now route through a single `backend/encoding_estimates` helper that applies the CQ curve calibrated against real NVENC results. Scan-time `estimated_savings_bytes` + new `video_conv_savings_bytes` column reflect the user's global CQ setting. Existing rows auto-backfill on first watcher cycle.

## [0.6.6] — 2026-05-20

### Fixed
- DVD IFO parser missed languages on discs where the audio/subp count byte was 0 but the attr entries were populated (a known authoring-tool quirk libdvdread has documented fallback for) — e.g. Fast-Walking (1982) surfaced its English track as `und`. Parser now falls back to scanning attrs for the first all-zero gap when the count byte is 0; positive counts are still trusted as-is.

## [0.6.5] — 2026-05-20

### Added
- **Disc track language detection.** Hand-rolled binary parsers for DVD `VTS_NN_0.IFO` and Blu-ray `.mpls` files now extract per-track language codes and patch them onto disc probe results before classify_audio_tracks runs. Discs no longer surface every audio/subtitle track as `und`; your existing `always_keep_languages` filter now selects correct tracks. Existing disc rows auto-backfill on first watcher cycle (idempotent via `settings.disc_lang_backfilled_v065`); the backfill runs the full classify pipeline so re-tagged rows carry the same schema as freshly-scanned ones. Parser failures fail open — disc still gets added with `und` tracks and a `[DISC-META]` warning logged.

## [0.6.4] — 2026-05-20

### Fixed
- Disc conversions reported as **failed despite succeeding**. After the encode landed and post-source-handling deleted the `VIDEO_TS/` (or `BDMV/`) subdirectory per the user's delete/trash setting, `rename_external_subtitles()` ran on the now-vanished parent and raised `FileNotFoundError`, which propagated up as a job failure. The encoded MKV was intact — only the job status was wrong. Helper now no-ops cleanly when the parent dir is missing (discs don't have sidecar subs anyway; their subtitles are internal PGS/VobSub streams). Also defends against any future race where the source disappears between encode and rename.

## [0.6.3] — 2026-05-20

### Fixed
- Disc rows sorted as "oldest" in date-based views because `os.path.getmtime` on the marker file (`VIDEO_TS.IFO` / `BDMV/index.bdmv`) returned the original DVD/BDMV authoring timestamp — often decades old — instead of when the user added the disc to their library. Both scanner and watcher now use the disc-root folder's mtime for `file_mtime` on disc rows, which reflects the actual "added to library" time. Regular file rows unchanged.

## [0.6.2] — 2026-05-20

### Fixed
- **DVD folder conversion (v0.6.0)** was non-functional: the design used a fictional `dvd:` ffmpeg input protocol that doesn't exist (the real libdvdread integration in ffmpeg is the `dvdvideo` demuxer, which only accepts ISO/block-device input, not folders). Every DVD probe failed with `Protocol not found`, the watcher silently shelved the path into an in-memory failure set, and no disc ever surfaced. v0.6.2 replaces it with ffmpeg's `concat:` protocol over the main-feature VOBs (identified by largest VTS_NN_1..N total size, excluding the VTS_NN_0 menu chunk). Verified end-to-end against a real disc (`Fast-Walking (1982)`, NTSC, 116 min, MPEG-2 + AC-3). Watcher now logs disc-probe failures loudly instead of dropping them on the floor. Blu-ray (`bluray:` protocol via libbluray) was already a real protocol and is unchanged.

## [0.6.1] — 2026-05-20

### Fixed
- Watcher not auto-discovering newly-dropped DVD `VIDEO_TS/` or Blu-ray `BDMV/` folders. The polling walk filtered files by video extension before the v0.6.0 disc-marker pre-pass could see them, so `.IFO` / `.VOB` / `.m2ts` were dropped at the walk stage and disc folders never registered. Watcher walk now classifies each directory for disc structure first (matching the scanner), records the marker file, and prunes recursion into the disc subdirectory. Manual rescan was unaffected.

## [0.6.0] — 2026-05-20

### Added
- **DVD and Blu-ray folder support.** Raw `VIDEO_TS/` and `BDMV/` folder structures are now scannable items: Shrinkerr detects them automatically, picks the longest title via ffmpeg's `dvd:/` / `bluray:/` protocols (libdvdread/libdvdnav/libbluray, already in the image), and transcodes that title to HEVC. Output is a scene-style MKV in the disc's parent folder; the original `VIDEO_TS/` or `BDMV/` subdirectory follows your existing post-conversion source-handling setting (delete / trash / backup). Combo discs with both VIDEO_TS and BDMV convert as Blu-ray. Main-feature only — extras and menus discarded.

## [0.5.26] — 2026-05-20

### Fixed
- Conversion failing on **10-bit H.264 sources (Hi10p, `yuv420p10le`)** with `ffmpeg exited with code 218` and "Impossible to convert between the formats supported by the filter 'graph -1 input from stream 0:0' and the filter 'auto_scale_0'". Pascal NVDEC (and older) don't support 10-bit H.264; QSV decode is 8-bit-only for H.264; most VAAPI drivers don't either. Pre-v0.5.26 our codec gate only checked the codec name (`h264` ∈ supported set → True), so the cmd builder emitted `-hwaccel cuda -hwaccel_output_format cuda` and a `scale_cuda=format=p010le` filter. ffmpeg then tried NVDEC, silently fell back to software decode (good), but the now-CPU frames couldn't bridge to the still-present CUDA filter (bad). Extended `hw_decode_supports()` to also check `source_pix_fmt`: any H.264 source with a `p10` / `10le` / `p12` / `12le` pix_fmt now takes the pure-software-decode path on all three HW backends. 10-bit HEVC is unaffected (Pascal+ NVDEC, Gen11+ QSV, and most VAAPI drivers handle it fine). Worker log now also reports the source pix_fmt alongside the codec when HW decode is skipped.

## [0.5.25] — 2026-05-19

### Fixed
- Dashboard "Source Types" pie and "Avg Reduction by Source" under-counted Remux jobs (showed only 1 even with many remuxes converted). Two compounding causes: (1) `_source_type()` checked `BluRay` before `Remux`, so scene-named files like `…1080p.BluRay.Remux.AVC…` always bucketed as Blu-ray; (2) v0.5.5's `rename_source_to_target_codec` strips the `Remux` tag post-conversion, so even with a fixed order the current `file_path` no longer carried the marker. Now categorizes Remux first, and reads the source-type from `original_file_path` when available (falling back to `file_path` for legacy jobs).

## [0.5.24] — 2026-05-19

### Fixed
- Audit pass for the v0.5.23 silent-fail pattern (unchunked SQL `IN (…)` / OR'd `LIKE` clauses): chunked the remaining at-risk sites that could exceed SQLite's variable / expression-depth limits with 1000+ items. Fixed: `queue_health_checks` folder→file expansion (same bug as v0.5.23 in the Scanner's bulk Health Check button), `rule_resolver.resolve_rules_for_batch` (called from estimate/queue add with the full user selection), `bulk job priority update`, `batch rename probe load`, `poster cache batch lookup`, watcher's `stale_paths` DELETE. Behaviour unchanged for typical selections; only adds resilience at scale.

## [0.5.23] — 2026-05-19

### Fixed
- Scanner's "Select all + Add to queue" with 1000+ folders silently returned `0 Files to process` in the estimate modal. The folder→file expansion built one OR'd LIKE clause per folder in a single SQL query — with ~1000+ folders the expression depth blew past SQLite's `SQLITE_LIMIT_EXPR_DEPTH` default of 1000 and the SELECT returned no rows. Chunked the expansion to 800 folders per query in both the estimate and add-from-scan paths.

## [0.5.22] — 2026-05-19

### Fixed
- Watcher's auto-queue path used the pre-v0.5.4 `is_x264()` codec check — only H.264 was treated as "needs conversion", so MPEG-2 / MPEG-4 / VC-1 / WMV files auto-discovered via filesystem watching never got a `convert` job even when those codecs were in the user's source_codecs list. Now uses `codec_matches_source(video_codec, source_codecs)` like the scanner and webhook paths. HEVC files were unaffected (correctly skipped either way).

## [0.5.21] — 2026-05-18

### Fixed
- "Merge external subtitles into video" and "Delete external subtitle files after merging" toggles weren't persisting — both fields existed in the UI but had zero wiring through `models.py` / `_ENCODING_DEFAULTS` / GET / PUT (same shape as the `reorder_native_audio` bug from issue #11). The worker's `_is_cleanup_enabled` missing-row fallback defaulted True, so external-sub merging happened invisibly even when the UI showed the toggles off. Wired both fields end-to-end, defaulted both off, and switched the worker's reads to `default=False` so unset DB rows match the UI's rendering. **Behaviour note**: existing installs that never explicitly toggled these were getting silent merging — after upgrade, merging stops unless the user opts in.

## [0.5.20] — 2026-05-18

### Fixed
- Subtitle tracks in the file's native language were kept by default even when they weren't in "Keep Subtitle Languages" — German subs on a German-audio movie etc. Pre-v0.5.20 audio and subs shared the `keep_native_language` rule, which makes sense for audio (keep the original audio track) but is rarely useful for subs. Split into a separate **"Auto-keep native language subtitle tracks"** toggle (Settings → Subtitles), default **off**. Existing users who relied on the old behaviour (SDH on same-language audio) can opt back in.
- Existing audio toggle label clarified from "Auto-keep native language tracks" to "Auto-keep native language **audio** tracks" — same setting, just no longer ambiguous about which media type it controls.

## [0.5.19] — 2026-05-18

### Fixed
- Conversion failing with `ffmpeg exited with code 234` / `Subtitle encoding currently only possible from text to text or bitmap to bitmap` on files with a multi-stream external sidecar subtitle (notably VobSub `.idx`/`.sub` pairs carrying multiple language streams in one file). The cmd builder emitted `-map 1:s` to pull every sub stream from each external input but only set a codec for the first output sub-stream index per file — ffmpeg picked its matroska default (`ass`/`ssa`, a text codec) for the remaining streams and tried to encode dvdsub bitmap → ass text. Added a catch-all `-c:s copy` after the per-stream specs so any unset external sub stream defaults to byte-copy; the per-stream specifiers above still win for the streams they name (webvtt → srt path preserved).

## [0.5.18] — 2026-05-18

### Fixed
- Disc-tier source tags now get normalized in the post-conversion filename: `BR-DISK` / `BD25` / `BD50` / `BD100` → `Bluray`, `DVD-R` / `DVDR` / `DVD5` / `DVD9` → `DVDRip`. The re-encoded file is no longer a disc rip, so the tag should reflect what the file actually is. Already-encoded forms (`Bluray`, `DVDRip`, `WEB-DL`, `HDTV` etc.) are left alone, as are unrelated tokens (`DVD-RW`, `DVD-RAM`). Scanner sibling-detection updated to match the new naming chain so disc-tier originals get skip-flagged when their re-encoded sibling already exists.

## [0.5.17] — 2026-05-18

### Added
- "Keep only the best track per always-keep language" toggle in Settings → Audio. Default on (preserves v0.5.16's smart-selection behaviour); turn off to keep every track in always-keep languages, pre-v0.5.16 style. Per-track overrides via the file editor still work in either mode.

## [0.5.16] — 2026-05-18

### Changed
- "Always Keep Languages" no longer locks every track in those languages. When a file has multiple tracks in the same always-keep language (e.g. 3 English tracks: EAC3 5.1, AAC 2.0, AAC commentary), only the highest-quality one — ranked by channels desc then codec quality (TrueHD > FLAC/PCM > DTS-HD MA > DTS > EAC3 > AC3 > AAC) — is kept by default; the others fall through to the standard rules. All tracks render as editable checkboxes so users can override per-track, even on always-keep languages. **Behaviour change for users with multi-track libraries**: re-scanning will mark redundant same-language tracks for removal. Issue #11.

## [0.5.15] — 2026-05-18

### Fixed
- "Reorder native language to first audio stream" toggle was entirely cosmetic — the field had no model definition, no DB default, no GET wiring, and no PUT branch, so saves were silently dropped and the worker's missing-row fallback always returned True. Now fully wired through the standard model → DEFAULTS → GET → PUT → cache-invalidation pipeline (issue #11). Default preserved as on; users who want the native track left in place can now actually turn it off.
- `keep_native_language` save did not invalidate the worker's in-memory cache, so changes only took effect after a container restart. Added to the cache-invalidation set alongside `reorder_native_audio`.

## [0.5.14] — 2026-05-14

### Fixed
- NVENC + NVDEC jobs failing with `CUDA_ERROR_INVALID_VALUE` on x264 sources with many reference frames. NVDEC's 32-surface hardware limit was exceeded because the H.264 decoder's thread count (defaulting to `nproc`) drove surface allocation past 32. Pin decoder threads to 1 whenever NVDEC is on — encoder threads still respect the `FFmpeg Threads Per Job` setting.

## [0.5.13] — 2026-05-14

### Changed
- Image hardening pass: `apt-get upgrade` at build time, NVENC base bumped from CUDA 12.3.1 / Ubuntu 22.04 to CUDA 12.6.3 / Ubuntu 24.04 (and Python 3.12). Same NVIDIA driver floor (525.60.13+). Knocks Docker Scout's High/Medium CVE counts down materially without changing runtime behaviour.

### Added
- `pip-audit` CI workflow scans `requirements.txt` weekly + on PRs that touch it. Informational (non-blocking) — surfaces vulnerable Python deps in the Actions tab.

## [0.5.12] — 2026-05-14

### Fixed
- "Saved by Library" no longer shows two rows for case-differing historical paths (e.g. `downloads` + `Downloads` from a directory rename). Fallback labels are normalized to start with a capital when entirely lowercase; mixed-case names (M2T2, TV1, user-set labels) untouched.

## [0.5.11] — 2026-05-14

### Fixed
- Dashboard "Saved by Library" now uses `MediaDir.label` (set via Settings) and falls back to the same `/media/<X>/...` volume-name logic the disk-space card uses — labels now match between the two cards. **Side effect**: nested MediaDirs (e.g. `/media/Misc/tv`) without an explicit label merge into the parent volume's row.

## [0.5.10] — 2026-05-11

### Fixed
- NVENC+NVDEC: drop `-pix_fmt` from encoder — `scale_cuda=format=X` already sets the surface format; leaving `-pix_fmt` made ffmpeg try and fail to bridge CUDA→CPU.

## [0.5.9] — 2026-05-11

### Added
- NVENC bit-depth dropdown (10-bit / 8-bit / Match source). 8-bit unblocks Maxwell cards; Match source picks per-job from probed pix_fmt.

### Fixed
- `-threads N` emitted post-encoder too — pre-input only capped decoder threads, leaving libx265 encode uncapped.

## [0.5.8] — 2026-05-11

### Fixed
- NVENC+NVDEC jobs failed on first encode. Added `scale_cuda=format=p010le` to convert nv12 CUDA surfaces to 10-bit on-GPU.

## [0.5.7] — 2026-05-11

### Added
- Hardware decode (NVDEC / QSV / VAAPI) paired with each encoder, plus opt-in libx265+NVDEC mixed mode. Native pairs default on; unsupported codecs fall back silently to software.
- Capability probe via `ffmpeg -hwaccels`; each toggle gated on matching encoder + backend availability.

### Changed
- VMAF is skipped on hardware-decoded jobs (needs software-decoded source frames). Surfaced via warning chip, per-toggle help text, and worker log.

### Fixed
- VAAPI native-pair filter chain no longer emits redundant `format=nv12,hwupload`.
- Remote workers now receive the 4 HW decode settings via the job payload.

## [0.5.6] — 2026-05-11

### Added
- `FFmpeg Threads Per Job` Settings slider (caps `-threads N`). Default `0` = ffmpeg auto.

### Changed
- Auth UX: Enable toggle moved to left side as a labelled chip, username/password fields always rendered (disabled when off), green active-auth banner.
- README troubleshooting entry with `sqlite3` one-liners to recover from auth lockout without nuking the data volume.

## [0.5.5] — 2026-05-11

### Fixed
- Filename rename after conversion now covers all non-h264 sources (MPEG-2, MPEG-4, XviD, DivX, VC-1, WMV, VP9). Was only matching x264/h264/AVC.

## [0.5.4] — 2026-05-11

### Fixed
- `scan_results.needs_conversion` recomputes when `source_codecs` setting changes (PUT handler + one-shot heal on upgrade). Existing rows scanned under a narrower source list were stuck at `needs_conversion=0`.

## [0.5.3] — 2026-05-11

### Fixed
- Date Added rule condition now appears in the rule-builder dropdown (v0.5.1 wired the backend but missed the hardcoded `<option>` list).

## [0.5.2] — 2026-05-11

### Fixed
- HEVC→HEVC audio-only re-encodes no longer leave files showing as NEW. Audio-rename path now sets `converted=1, is_new=0, new_detected_at=NULL`; one-shot heal repairs already-broken rows.

## [0.5.1] — 2026-05-08

### Added
- `date_added` rule condition (newer than / older than, hours/days/weeks). Sourced from `scan_results.new_detected_at`.

## [0.5.0] — 2026-05-08

### Added
- Auto-queue priority Settings dropdown (Normal / High / Highest). New files inherit this priority when auto-queued.

### Fixed
- `encoding_rules` now apply to auto-queued files (previously bypassed rule engine). **Behavior change**: rules you wrote thinking they only applied to manual queueing now apply to auto-queue too.

## [0.4.9] — 2026-05-08

### Fixed
- **Conversion failing with `Invalid UTF-8 in decoded subtitles text`** on whole series with non-English / older releases. Root cause: when `merge_external_subs` was enabled and the folder had a sidecar `.srt` file, the converter mapped it as a separate ffmpeg input AND used `-c:s srt` to re-encode it — forcing a decode→encode roundtrip through ffmpeg's strict UTF-8 SRT encoder. SRT files in the wild are frequently Windows-1252 / ISO-8859-1, which fail the UTF-8 validator and abort the entire encode with exit code 69 (`Conversion failed!`). Fix: byte-copy SRT/ASS/SSA external subs (`-c:s copy`) instead of re-encoding. Both `backend/converter.py` and `backend/audio.py` had the same bug; both fixed. Most MKV players handle non-UTF-8 SRT via charset auto-detection, so the byte-copy result is more compatible than what the re-encode would have produced anyway.
- **Failed jobs not showing the ffmpeg command + log in the new collapsible sections** that v0.4.8 added. Backend bug: the converter's failure return paths only included `error` (the short message) — `ffmpeg_command` and `ffmpeg_log` weren't included on failure, so the worker never wrote them to the DB. Frontend dutifully looked for fields that were always null. Fix: failure returns now include both fields, and the worker calls `update_conversion_log` on failure (with `encoding_stats=None`) parallel to the success path.

## [0.4.8] — 2026-05-08

### Added
- **Failed-job expand now shows the ffmpeg command and full ffmpeg log.** Previously expanding a failed job in the Completed tab only revealed a short `error_log` snippet — useful for "file not found" but useless for diagnosing real ffmpeg failures (codec rejections, mux errors, etc.). The expanded view now lazy-loads the same `getJobLog` payload completed jobs use and renders both the ffmpeg command and the full stderr log behind collapsible `<details>` toggles.

### Fixed
- **Real ffmpeg error survives the rolling buffer.** The converter's failure path used to take the last 10 non-progress lines from a 20-line rolling buffer to populate `error_log`. For MKVs with heavy stream metadata (e.g. 5+ subtitle streams each carrying a block of `_STATISTICS_*` tags), those 20 lines could be entirely metadata, pushing the actual error message out before it was captured. Now the converter maintains a sticky `error_lines` list that retains any line matching ffmpeg error patterns (`[error]`, `Error `, `Failed`, `Could not`, `Invalid `, etc.) as it's emitted, capped at 50 lines. The failure path prefers these matched lines over the rolling buffer when populating `error_log` — the actual error is preserved no matter how much metadata precedes it.

## [0.4.7] — 2026-05-08

### Added
- **Audio conversion details in the Completed-tab job report.** The expanded view now shows e.g. `Audio: DTS-HD MA → EAC3 640kb` whenever Shrinkerr re-encoded one or more audio tracks during conversion. Triggered by either the lossless auto-conversion path (TrueHD / DTS-HD MA / FLAC / PCM tracks → user-selected lossy codec) or the global `audio_codec != "copy"` setting. Sources are deduped + sorted; multiple distinct source codecs render as `TrueHD + DTS-HD MA → EAC3 640kb`.

### Fixed
- **Seasons now sort numerically in the Scanner file tree and file list.** Previously "Season 11" sorted before "Season 2" because of lexicographic string compare. Switched all four `localeCompare` sites (FileTree node sort, FileTree file sort, PosterGrid title sort, PosterGrid section sort) to use `numeric: true`, which makes embedded digits compare as numbers. Affects any name with a numeric suffix (Season N, Disc N, Part N, etc.).

## [0.4.6] — 2026-05-07

### Added
- **Queue page now shows a banner when stream-pause is active.** Previously the only visible signal that v0.4.5's SIGSTOP had taken effect was the progress bars freezing — the manual Pause/Start button stayed unchanged because manual pause and stream-aware pause are independent states. The banner reads "Encoding paused — active stream(s) on \<Plex / Jellyfin / Emby\>" with a count of frozen jobs, and disappears the moment the stream ends and SIGCONT fires. Surfaced via a new `stream_pause` field on `GET /api/jobs/stats`.

## [0.4.5] — 2026-05-07

### Changed
- **Pause-on-stream now actually pauses running encodes** (Plex / Jellyfin / Emby). Previously the worker only delayed *new* jobs from starting while a stream was active; currently-running ffmpeg processes were left untouched. Now the worker sends SIGSTOP to every active ffmpeg subprocess when a stream starts, freezing them at zero CPU / zero disk-IO. SIGCONT on stream-end resumes from the exact frame they stopped at — no work lost. The pause-check loop runs every 15 seconds regardless of `len(_active_tasks)`, so the freeze takes effect within one cycle of a stream starting.
- **Default for `*_pause_transcode_only` flipped from `true` to `false`** for all three media servers. Under the new SIGSTOP behavior, even direct-play streams mean "user is watching", so pausing is appropriate; the previous "transcoding only" default was a holdover from when pause-on-stream just delayed dispatch and direct-play didn't compete for transcode CPU. Existing users with this setting stored in DB are unaffected; the new default only applies to fresh installs and freshly-toggled fields.
- Updated Schedule page UI copy to reflect the real-pause behavior (mentions SIGSTOP/SIGCONT explicitly so users know it's lossless).

## [0.4.4] — 2026-05-07

### Fixed
- **Jellyfin/Emby Stream-Aware Scheduling toggles didn't persist visually.** Save toast appeared, DB write succeeded, but reloading the page showed the toggles disabled again. Root cause: the `GET /api/settings/encoding` response builder didn't include `*_pause_on_stream`, `*_pause_stream_threshold`, or `*_pause_transcode_only` for Jellyfin or Emby — only Plex's pause keys were assigned. The frontend had no value to read back, so React initialised the toggles from `undefined` and rendered them as off. v0.4.2 fixed the PUT side; v0.4.4 fixes the GET side. The `test_jellyfin_settings_round_trip` and `test_emby_settings_round_trip` tests in `test_routes.py` now assert all three pause keys round-trip correctly (would have caught this earlier).

## [0.4.3] — 2026-05-07

### Added
- **Pause-on-stream UI for Jellyfin and Emby.** The backend keys (`jellyfin_pause_on_stream`, `jellyfin_pause_stream_threshold`, `jellyfin_pause_transcode_only`, plus the Emby trio) have existed for a while but were unreachable from the Settings UI — only Plex had visible controls. The "Plex / Jellyfin / Emby Stream-Aware Scheduling" panel on the Schedule page now has three sub-sections, one per server, each with the same enable / threshold / transcode-only controls. One "Save Streaming Settings" button persists all nine keys.

### Fixed
- **`*_watched` rule conditions always returned False.** All three media-server `sync_*_metadata_cache()` functions write `watch_status` rows into the shared `plex_metadata_cache` table, but the `plex_watched`, `jellyfin_watched`, and `emby_watched` rule resolvers were stubs that ignored the cache and returned `False` unconditionally. Rules using "Watched" as a condition silently never matched. Fix: collapse all three resolvers into one shared implementation that reads the `watch_status` rows. Folders without a cached watch_status (sync hasn't run, or folder isn't in any watched library) still return False to avoid spurious matches.
- **Resume notification only fired for Plex.** When a long-running stream ended, the worker logged `[WORKER] Resuming — Plex streams ended` if it was Plex's pause flag set, but the `_jellyfin_pause_logged` and `_emby_pause_logged` flags got stuck on `True` forever — the resume log never fired and re-pausing on a subsequent stream wouldn't print "Pausing" again because the flag was still set. Fix: extend the resume branch to clear all three flags and emit a per-server resume log line.

## [0.4.2] — 2026-05-07

### Fixed
- **Test Connection always failed with "URL and API key required"** for Jellyfin (and inherited by v0.4.0 Emby). Root cause: the `PUT /api/settings/encoding` save handler only persisted `jellyfin_url` / `emby_url` to the DB. The other 8 fields per server (`*_api_key`, `*_user_id`, `*_path_mapping`, `*_scan_after_conversion`, `*_empty_trash`, `*_pause_on_stream`, `*_pause_stream_threshold`, `*_pause_transcode_only`) were silently dropped by the handler — fields existed on the model and showed up in `_ENCODING_DEFAULTS` and the GET response, but `update_encoding_settings` never wrote them. Pre-existing for Jellyfin since it was added; Emby inherited the same gap. Effect: `_get_*_settings()` always returned an empty `*_api_key`, the connection test bailed early with "URL and API key required". Fix: 16 new persist branches in `update_encoding_settings` (8 jellyfin + 8 emby), with `****` masking-roundtrip guards on the api_key fields. Added `test_jellyfin_settings_round_trip` and `test_emby_settings_round_trip` to lock the behavior in.

## [0.4.1] — 2026-05-07

### Fixed
- `parse_ffmpeg_progress` returned `None` (instead of a progress dict with `fps` populated) when ffmpeg emitted a progress line but the source file's duration couldn't be determined. Effect: corrupt or in-progress mkv files showed no fps readout updates during conversion — the worker's progress callback went silent until the encode finished. Fix: when neither time-based nor frame-based progress ratio is computable but the line carries an `fps=` field, return `{"progress": 0.0, "fps": <parsed>, "eta_seconds": None}` so the UI keeps animating. Test in `backend/tests/test_converter.py` for this case (pre-existing, never green) now passes.

## [0.4.0] — 2026-05-07

### Added
- **Emby integration** at full feature parity with Jellyfin: library refresh after each conversion, active-stream detection (pause encoding when someone's watching), watched-status sync for queue prioritization, rule-engine inputs (Emby tag + watched-status condition types; genre/library shared with the existing Plex pipeline), bulk metadata sync (`POST /api/rules/sync-emby`), path mapping, connection test. New Emby section in Settings → Integrations. Nine new settings keys (`emby_url`, `emby_api_key`, `emby_user_id`, `emby_path_mapping`, `emby_scan_after_conversion`, `emby_empty_trash`, `emby_pause_on_stream`, `emby_pause_stream_threshold`, `emby_pause_transcode_only`). New `backend/emby.py` mirrors `backend/jellyfin.py` 1:1; Emby's HTTP API is ~90% identical to Jellyfin's so the integration shares the `Authorization: MediaBrowser Token=...` header and the same `/Library/Refresh`, `/Sessions`, `/Library/VirtualFolders`, `/Users` endpoints. Emby URL is added to the SSRF allowlist and (drive-by fix) so is Jellyfin's, which was previously unprotected. Synthetic API-shape unit tests for `backend/emby.py` (`backend/tests/test_emby.py`).

## [0.3.138] — 2026-05-07

### Removed
- "Re-resolve cached posters" Settings section (both buttons), the `POST /api/posters/re-resolve` endpoint, and the `reResolvePosters` API export. The "Re-resolve all auto-matched" path was redundant with the type-impossible cache invalidation (v0.3.111+) and the per-release one-shot purge migrations (v0.3.116+); the "Re-resolve placeholders" path is replaced by an automatic 7-day TTL on `source='placeholder'` rows in `resolve_posters` — stale placeholders re-resolve on next read.

## [0.3.137] — 2026-05-07

### Fixed
- Newly-converted Shrinkerr files (Coroner, Conviction, Conversations with Friends, Cook at all Costs, …) showing as NEW with `converted=0` despite successful conversion jobs. **Root cause: the worker's late post-conversion scan_results UPDATE was destroying the early site's correct work.** Both sites use a v0.3.130 DELETE+UPDATE pattern; the early site (status='running') correctly renames h264 row → h265 with converted=1. The late site (status='completed', after `update_status`) then DELETEs the just-renamed row at h265, then UPDATEs WHERE file_path=h264 (matches 0 rows because already renamed). Net: scan_results loses the row entirely, the next watcher poll re-INSERTs it with `is_new=1, converted=0, new_detected_at=now`. v0.3.130 introduced this regression when it added watcher-race protection to both sites; pre-v0.3.130 the late site was just a no-op rename. Fix: late site now checks if a row at `current_file_path` already has `converted=1` and skips the destructive DELETE+UPDATE if so. Plus a one-shot heal that retroactively fixes all rows wiped by this bug.

## [0.3.136] — 2026-05-06

### Fixed
- Newly-converted items still showing the NEW badge despite v0.3.132/.134/.135. Root cause: the Scanner UI computes `is_new` from the `new_detected_at` timestamp (`scan.py:1221`), not from the `is_new` column the prior heals were clearing — the `is_new` column turned out to be vestigial UI-side. For Sonarr→Shrinkerr pipelines completing within 24h of the original h264 drop, `new_detected_at` was preserved through the worker's rename UPDATE and the badge stayed lit. Fix: also set `new_detected_at = NULL` in all three worker post-conversion UPDATE sites, plus a one-shot startup heal that clears `new_detected_at` on every row already flagged `converted=1`.

## [0.3.135] — 2026-05-06

### Fixed
- One-shot re-run of the v0.3.132 post-conversion heal under a new flag. Conversions completed between the v0.3.132 deploy and the v0.3.134 deploy still had `is_new=1` (watcher race was fixed but the worker still preserved is_new on rename). The v0.3.132 heal flag was already set, so the migration wouldn't re-trigger on its own. v0.3.135's flag heals those in-between rows on first boot.

## [0.3.134] — 2026-05-06

### Fixed
- Newly-converted items still showing in the new-files list (Conviction, Carmen Curlers, Conversations with Friends). v0.3.132 fixed the watcher race that was causing `converted=0` on the post-conversion row, but the worker's UPDATE preserved the original row's `is_new=1` (set by the watcher when Sonarr first dropped the h264 file). Sonarr→Shrinkerr pipelines therefore landed at `is_new=1, converted=1` instead of `is_new=0, converted=1`. Fix: add `is_new = 0` to all three worker scan_results UPDATE sites (early post-rename UPDATE, late post-rename UPDATE, in-place UPDATE for jobs without a rename). The v0.3.132 startup heal already cleared this on existing rows; v0.3.134 prevents the next conversion from re-creating the symptom.

## [0.3.133] — 2026-05-06

### Fixed
- TV folders with `[tvdb-N]` getting wrong-type matches from Plex (`Charlie's Angels (1976) [tvdb-77170]` → 2000 movie poster) or stuck at `media_type=None` (Chase, Chicago Hope). Plex was the FIRST resolver in the chain; once it returned anything, `source != "placeholder"` and the authoritative TVDB-find never ran. Plex's global title-only fallback was happily matching wrong-type/untyped entries for ambiguous show names. Fix: reject Plex's answer when it disagrees with the bracket family (TV folder + Plex says movie/None → fall through to TVDB-find). Plus extend the type-impossible cache invalidation to catch `media_type=None` on `[tvdb-N]` folders so existing stuck rows re-resolve.

## [0.3.132] — 2026-05-06

### Fixed
- Newly-converted files showing as "new" with `converted=0`. Watcher's stale-row cleanup deleted the original h264 scan_results row before the worker's post-rename UPDATE could land — UPDATE then matched 0 rows, watcher re-INSERTed at the h265 path with `is_new=1`. Fix: skip stale-deletion for paths with a pending/running job (mirrors scan.py's orphan-cleanup guard). Plus a one-shot startup heal that retroactively sets `converted=1, is_new=0` on existing rows whose file_path matches a successful convert/combined job.

## [0.3.131] — 2026-05-06

### Fixed
- `/api/posters/resolve` returning 500 with `NameError: name 'has_explicit_id' is not defined`. Pre-existing reference inside `_backfill_one` to a variable that was never defined in that scope — the dir-label fallback and TVDB-implies-TV branch both used it. Threw on every resolve call that hit media_type backfill (i.e. any folder with `media_type` still NULL), which was a lot of TV1's filtered subset. This was the actual cause of "TV1 posters don't load" — not the cache state, not network, not rate limits. The endpoint just couldn't return.

## [0.3.130] — 2026-05-05

### Fixed
- `[WORKER] ... scan_results update failed (non-fatal): UNIQUE constraint failed: scan_results.file_path` after a conversion finishes. Race with the file-watcher: the watcher tick that runs in parallel with the worker can spot the post-rename file appear on disk and insert a fresh `scan_results` row at the new path before the worker finalises. The worker's UPDATE then trips the UNIQUE constraint and the `converted=1`/`needs_conversion=0` flags never land — the file shows up as still-needs-conversion in the Scanner. Both update sites now delete any conflicting row at the new path first; worker's just-probed post-conversion state is authoritative anyway.

## [0.3.129] — 2026-05-05

### Fixed
- Sonarr/Radarr rescans intermittently failing with `ReadTimeout`. The flat 15 s timeout covered both connect and read, but the slow operation is the initial `GET /api/v3/movie` (or `/api/v3/series`) listing — large libraries on modest hardware easily take 20-40 s to serialise. Switched to a structured `httpx.Timeout(connect=5, read=60, ...)` so connect stays short (don't wait on an unreachable host) but the listing has room to complete. The list is cached for 5 minutes anyway, so the slow path only fires once per cache window.

## [0.3.128] — 2026-05-05

### Fixed
- Reverted v0.3.121's "skip backend image fetch for TMDB CDN URLs" optimisation. It traded a one-time download cost on resolve for a per-page-load browser fetch — cache reads stopped being instant because the browser had to fetch from `image.tmdb.org` every time. On filtered Scanner views with hundreds of cards, the browser's per-host connection limit + TMDB CDN variability made posters trickle in or never load. Backend now downloads + base64-caches every poster on resolve so cache reads render instantly, the way they did pre-v0.3.121.
- Lazy backfill for URL-only cache rows written during v0.3.121-127: on cache read, any row with `source` of `tmdb`/`tmdb-manual` whose `poster_url` is still a CDN URL (not a `data:` URI) gets its image downloaded inline (bounded concurrency 8) and the cache row updated. One-time-per-row hit; subsequent reads are instant.

## [0.3.127] — 2026-05-05

### Fixed
- Manual Fix-match overrides are now NEVER auto-invalidated. Pre-v0.3.127, both the v0.3.116 mass `[tvdb-N]` purge migration AND the type-impossible cache invalidation in `resolve_posters` deleted rows regardless of source — so user-set `tmdb-manual` rows got nuked alongside broken auto-resolved ones, and the next resolve wrote a (potentially wrong) auto match back. Symptom: "I manually fixed Rush Hour and it un-fixed itself." Both code paths now skip rows with `source='tmdb-manual'`. (Already-deleted manual fixes from v0.3.116's run can't be recovered — those need to be redone once.)
- `[RADARR] Rescan failed:` and `[SONARR] Rescan failed:` log lines could end with an empty error message when `str(exc)` was empty for the exception type. Now falls back to the exception class name so the line is always informative.

## [0.3.126] — 2026-05-05

### Fixed
- Posters silently failing to load on filtered Scanner views: TMDB resolver helpers (`_resolve_tmdb`, `_resolve_tmdb_tvdb`, `_resolve_tmdb_search`) treated any non-200 response as "no match" and returned a placeholder, including for 429 rate-limit responses. The frontend then re-queued the same paths on every render, hammering TMDB and getting 429'd again — visible posters stuck on placeholder forever. New `_tmdb_get` wrapper honours the `Retry-After` header (capped at 5 s) and retries up to 2 times on 429. Most likely to bite users on the bundled `SHRINKERR_TMDB_API_KEY` (shared across deployments → trips per-key rate limits more easily); setting your own TMDB key in Settings → Connections still recommended for heavy use.

## [0.3.125] — 2026-05-05

### Fixed
- "Audio removed" row in job reports showed only the track count, not languages — while "Subs removed" showed both. v0.3.123's combined-job code referenced `raw_tracks` which is only defined inside the audio-only branch; for combined jobs the variable wasn't yet in scope and the audio language list came back empty. Both paths now pull from `probe.get("audio_tracks", [])` for parity.

## [0.3.124] — 2026-05-05

### Fixed
- "Lossless → EAC3" badge fired on files where the lossless track was being *removed* — the file-level `has_lossless_audio` flag didn't know about the job's removal list, so a Bluray rip with AC3 + TrueHD where the TrueHD was the one being dropped still showed the transcode badge even though no transcode would happen. `/scan/tracks-by-path` now stamps `is_lossless` on each individual track; the queue page checks whether any *kept* track is lossless before showing the badge.

## [0.3.123] — 2026-05-05

### Added
- Combined jobs (video re-encode + inline audio/sub cleanup) now record track-removal info on `encoding_stats` and surface it in the Completed-tab expanded view: "Audio removed: N (langs)" / "Subs removed: N (langs)". v0.3.117 added these for audio-only jobs; this brings parity for combined. Frontend gate widened from `job_type === "audio"` to "presence of removal fields", so any job that performed cleanup surfaces it.

## [0.3.122] — 2026-05-05

### Fixed
- Add-to-Queue modal showed CQ 20 instead of the user's configured `nvenc_cq` (e.g., 27) on most files. Content-type detection (default-on) was classifying any non-anime/grain/animation/remux release as `"default"` and overriding the user's global with content-detect's hardcoded `default` profile (CQ 20 at 1080p). Fix: when content-detect classifies as `"default"` (no specific signal), fall through to the user's global CQ — specific classifications still use their tuned values, which is what content-detect is meant for.

## [0.3.121] — 2026-05-05

### Performance
- Posters trickling in over ~1 minute after a filter change: each uncached folder triggered a backend `_download_image` that fetched the TMDB CDN poster server-side and base64-encoded it into the response. For a few hundred uncached folders (common after v0.3.116's mass cache invalidation) this serialised everything behind a slow fetch+encode step. Fix: skip the backend fetch for TMDB CDN URLs (they're publicly accessible — the browser fetches them directly in parallel) and bump resolve concurrency 8→16. Plex posters still backend-proxy because they need the auth token attached.

## [0.3.120] — 2026-05-05

### Fixed
- Worker-capability detection (Nodes page pills, job routing) was advertising QSV and VAAPI on NVIDIA-only hosts because it just checked for any `/dev/dri/renderD*` entry — NVIDIA's `renderD128` exists but Intel/AMD encoders can't use it. Settings' encoder-caps endpoint already vendor-matched render nodes via sysfs (v0.3.90+), so the two paths disagreed. Worker detection now reuses the same `_intel_render_node()` / `_vaapi_render_node()` helpers from `encoder_caps.py`.

## [0.3.119] — 2026-05-05

### Fixed
- Worker Nodes capability pills used a binary `cap === "nvenc"` check, so a host with libx265 + QSV + VAAPI + NVENC showed four pills with three identical "CPU (x265)" labels. Now each encoder gets its own pill: `libx265 (CPU)`, `QSV (Intel)`, `VAAPI (GPU)`, `NVENC (GPU)`.

## [0.3.118] — 2026-05-05

### Fixed
- Monitor page contradicted itself when NVENC was detected via test-encode but `nvidia-smi` was unavailable (e.g., NVIDIA Container Toolkit running without the `utility` capability): the prose said "No NVIDIA GPU detected on this host — Shrinkerr will use CPU encoding (libx265)" while the chip below showed ✓ NVENC. The Encoding Capability card now branches on the local node's capabilities and explains the asymmetric state — NVENC available, GPU stats unavailable, with the toolkit-capability fix as the likely cause.

## [0.3.117] — 2026-05-05

### Added
- Audio-only cleanup jobs now produce a populated job report. `remux_audio` returns the ffmpeg command, log tail, and size/bitrate stats; the worker augments `encoding_stats` with the per-track removal info (counts + languages); the Completed-tab expanded view renders an audio-cleanup-flavoured stats block (drops codec/bitrate rows, adds "Audio removed" / "Subs removed" with language breakdown). Pre-v0.3.117 these jobs landed in the DB with empty conversion logs, so the v0.3.115 follow-up audio job spawned after a discarded combined encode showed up in the queue but had no visible report.

## [0.3.116] — 2026-05-05

### Fixed
- One-shot mass invalidation of every cached `[tvdb-N]` poster row on first read after upgrade. v0.3.111 made the resolver type-strict and v0.3.112 switched TV title-search to `/search/tv` with year filtering, but stale rows written before those fixes (placeholder rows that pre-fix search couldn't resolve, TV→TV year mismatches, etc.) stayed cached and the narrower per-read invalidation didn't catch them. Forces fresh re-resolution through the now-correct paths. Single tracked-via-settings flag so it runs exactly once.

## [0.3.115] — 2026-05-04

### Fixed
- Combined jobs (video + audio/sub cleanup) discarded for negative savings were losing their cleanup work entirely. v0.3.69 added an audio-only follow-up enqueue for this case, but `add_job`'s de-dup guard sees the still-running original job for the same file_path and silently returns its id — no new row gets inserted. Fix: `add_job` now accepts an `exclude_job_id` so the follow-up enqueue can ignore the in-flight job it's spawned from.

## [0.3.114] — 2026-05-04

### Fixed
- v0.3.110's avg-fps fix only applied to the local `progress_cb` — the remote-worker `/api/nodes/report-progress` endpoint wrote `fps` directly via raw SQL with no phase gating, so multi-node deployments still had VMAF / audio-cleanup fps overwriting the encoding fps on each job row. Daily avg-fps charts kept showing ~30 fps. Same gate added there: persist fps only when `step in ("", "converting")`.

## [0.3.113] — 2026-05-04

### Fixed
- Audio classifier was reading `always_keep_languages` from the in-memory env-only config object, not the DB-backed user setting. So adding "eng" to Always-keep via the UI had no effect on audio cleanup — English audio on a non-English-native film got marked for removal. Subtitle cleanup was unaffected (it had a parallel DB-loader). Fix: audio classifier now uses the same DB-loader pattern; existing scan rows need a re-scan to re-classify with the correct list.

## [0.3.112] — 2026-05-04

### Fixed
- Title-search fallback was using TMDB's `/search/multi` whose `year` parameter only filters movies — TV shows came back year-blind and then got dropped by our type filter, leaving newly-added TV folders like `Nashville (2012)`, `Lost Girl (2010)`, `One Day at a Time (2017)` as "no match" even though TMDB had the show. Fix: typed endpoints (`/search/tv` with `first_air_date_year`, `/search/movie` with `year`) when a type hint is set; `/search/multi` only when no hint. Same fix in the manual-search modal so its candidates match the auto-resolver's.
- Cache invalidation for type-impossible rows now also honours dir labels: a folder under a "TV Shows"-labelled dir cached as `media_type="movie"` (or vice versa) is dropped and re-resolved. Pairs with the v0.3.111 `[tvdb-N]+movie` invalidation; together they cover both bracket-driven and label-driven type strictness.

## [0.3.111] — 2026-05-04

### Fixed
- TV folders with `[tvdb-N]` brackets could match to movies (e.g., `Matador (2014) [tvdb-281467] → Matador (1986)`). Fix: TVDB-ID lookup now returns ONLY tv_results, never falling back to movie cross-references; mismatches fall through to the type-constrained title search instead.
- Stale wrong-type cache rows are now invalidated on read: a `[tvdb-N]` folder cached with `media_type="movie"` is forced to re-resolve once. One-shot self-healing for entries written by the pre-fix resolver.

### Changed
- "Fix poster match" modal title is now "Fix match".

## [0.3.110] — 2026-05-03

### Fixed
- Avg FPS chart and daily fps stats showed ~30 fps after a job completed even when the actual encoder was running at ~200. The same `progress_cb` was reused for VMAF analysis, which writes the libvmaf analyser's fps (~30) over the encoding fps just before the job finalises. Fix: `progress_cb` now only persists fps during the encoding phase (`step=None` / `"converting"`), and `update_progress(fps=None)` preserves the existing column instead of NULLing it. Daily stats heal as new jobs complete; existing rows keep the wrong number until [reseed via `backfill_daily_stats` would help, or just wait for the chart to roll forward].

## [0.3.109] — 2026-05-03

### Changed
- Dashboard disk-space breakdown now names rows by physical mount instead of user-set label. `/media/<X>/...` paths show `<X>` (the per-disk segment); other paths show their first segment. Reverts the v0.3.101 label-preference for this card — multiple disks sharing a label (e.g., several drives all labelled "Movies") was masking which physical mount was low on space.

## [0.3.108] — 2026-05-03

### Performance
- Queue Completed/Failed tabs were slow to load (~10-15 s on 18K completed jobs) because the list-fetch was doing `SELECT *` and pulling `ffmpeg_log`, `ffmpeg_command`, and `encoding_stats` — per-job detail columns that can each be tens of KB. Fix: list endpoints now SELECT a slim column set excluding those three; the per-job log endpoint still serves them on row expansion. Same payload for Failed (where 200KB of ffmpeg stderr per job adds up fast). Computed dynamically from `PRAGMA table_info` so future schema additions auto-include.

## [0.3.107] — 2026-05-03

### Changed
- VMAF re-measure global banner now shows progress only and clears on completion. The outcome summary (rescued / unchanged / skipped) renders inline next to the Re-measure button in Settings → VMAF where the click happened, instead of as a top-of-page banner the user might miss.

## [0.3.106] — 2026-05-03

### Fixed
- "Lossless → EAC3" badge missing from the Now-Converting card on jobs with DTS-HD MA audio. The frontend was running its own client-side codec/profile match that only recognised exact strings `"dts-hd ma"` / `"dts-hd hra"`, so variants like `"DTS-HD Master Audio"` or `"DTS-HD MA + DTS:X"` slipped through. Fix: backend now computes `has_lossless_audio` in `/scan/tracks-by-path` using prefix matching (`dts-hd m*` / `dts-hd h*`); frontend trusts that flag instead of duplicating the check.

## [0.3.105] — 2026-05-03

### Added
- Global VMAF re-measure progress banner: shows current file + X-of-N count + progress bar from any page while a re-measure pass is running, plus a brief "X rescued, Y unchanged, Z skipped" summary on completion. Previously the only way to see progress was to stay on Settings → VMAF.

## [0.3.104] — 2026-05-03

### Fixed
- VMAF re-measure button stuck at 0 candidates when backups were disabled. `original_file_path` was only being recorded when a backup file was created, so users with `trash_original_after_conversion=true` or `backup_original_days=0` had no way to re-measure suspect scores. Fix: record the pre-rename source path on every completed job. Going-forward fix only — legacy jobs with NULL `original_file_path` need a manual SQL update.

## [0.3.103] — 2026-05-02

### Fixed
- NVENC capability detection skipped the test encode when `nvidia-smi` failed, so hosts where NVENC works but nvidia-smi isn't exposed (e.g. NVIDIA container runtime without the `utility` capability) showed "no NVIDIA GPU detected" on Monitor while actively converting via NVENC. Fix: always run the 1-frame test encode and trust rc==0; the test correctly fails on hosts without a real GPU.

## [0.3.102] — 2026-05-02

### Fixed
- Codec-tag rename in output filenames missed scene variants with a literal separator (`H.264`, `h-264`, `h_264`) — files came out HEVC but kept the misleading H.264 in their name. Fix: regex now allows an optional `.`/`-`/`_` between the letter and the digits. Existing files keep their stale names; future conversions rename correctly.

## [0.3.101] — 2026-05-01

### Fixed
- Dashboard disk-space breakdown ignored the user-set label and derived volume names from the path's 2nd segment, e.g. `/downloads/completed` showed as "completed" instead of the UI label "Downloads". Fix: prefer `media_dirs.label` when set, fall back to path-derived name.

## [0.3.100] — 2026-05-01

### Fixed
- Empty Plex trash after scan was failing for movies. Fix: `empty_plex_trash` now waits 15 s before issuing the request, scheduled as a detached background task so batch jobs don't block.

## [0.3.99] — 2026-05-01

### Fixed
- `[NODES] 401` advisory was flooding logs on every failing worker request. Fix: throttled to once per 5 min per (node_id, failure_kind).

## [0.3.98] — 2026-05-01

### Fixed
- Add-to-Queue modal showed inconsistent savings as the CQ slider moved. Fix: response now returns the median per-file CQ that actually drove the savings, so the slider initializes to a matching value.
- Estimate now also honors `libx265_crf_override` — pre-v0.3.98 only `nvenc_cq_override` was checked, so libx265 users got no estimate update from the CRF slider.

## [0.3.97] — 2026-05-01

### Fixed
- Per-folder rescan could leave the folder permanently empty if the walk silently failed. Fix: switched from delete-then-rewrite to upsert-then-orphan-cleanup; orphan delete only runs for paths that walked without raising.

## [0.3.96] — 2026-05-01

### Fixed
- Scanner poster view showed "No files scanned yet" when search filtered down to zero matches. Fix: PosterGrid empty-state now also checks `search` and `allowedPaths` (mirrors FileTree).

## [0.3.95] — 2026-04-30

### Documentation
- Settings → Encoding help text on Intel encoders now flags three gotchas: flat QSV preset cost curve, CQ↔CRF rough cross-encoder mapping, prefer QSV over VAAPI on Intel.
- README "Intel/AMD GPU support" reflects one external tester confirming end-to-end on Ubuntu 24.04 + modern Intel iGPU.

## [0.3.94] — 2026-04-30

### Fixed
- Settings → Default Encoder dropdown was hiding NVENC when caps reported `nvenc: false`, leaving the select desynced from saved state. Fix: NVENC and libx265 always render; QSV/VAAPI also render whenever they're the saved value.

## [0.3.93] — 2026-04-30

### Added
- Optional QSV look-ahead rate control toggle in Settings → Encoding (off by default; trades ~10-20% throughput for a small quality bump).

## [0.3.92] — 2026-04-30

### Fixed
- vpl-gpu-rt build (v0.3.89's addition) was OOM-killing the GHA free runner mid-link of `mfx_common_hw`. Switched to memory-conservative cmake config (`MinSizeRel` + `IPO=OFF` + `BUILD_TESTS=OFF`) and serial build (`--parallel 1`). Build takes ~10 min instead of ~5 min on the free runners but stays under the 7 GB budget. Cache hits make subsequent releases fast.

## [0.3.91] — 2026-04-30

### Fixed
- TMDB resolver now falls through to title-search even when an explicit bracket ID was parsed but TMDB couldn't resolve it. Pre-v0.3.91 a folder like `Man on Fire (2026) [tvdb-433027]` would be left unmatched (or, if the cache row pre-dated v0.3.83, mismatched to the 2004 movie) when TMDB's TVDB cross-reference index didn't yet have that ID mapped. The bracket family still drives the title-search media_type hint (`[tvdb-N]` → TV-only filter; `[ttN]` / `[tmdb-N]` → movie-only), and v0.3.83's strict year matching still applies — so falling through is much safer now than when v0.3.56 originally added the gate.

### Performance
- GHA build cache scope consolidated from per-variant (4 scopes) to per-Dockerfile (2 scopes). The heavy apt + libva + vpl-gpu-rt build layer is byte-identical across `:latest` / `:edge` and `:nvenc` / `:edge-nvenc` pairs; sharing scope lets the second variant cache-hit the heavy work the first did. Saves ~10 minutes of CI per release pair on cache hits.

## [0.3.90] — 2026-04-30

### Fixed
- Render-node auto-detection on multi-GPU hosts. Pre-v0.3.90 the QSV / VAAPI ffmpeg commands hardcoded `/dev/dri/renderD128`; on a host with both an Intel iGPU and a discrete NVIDIA card (NUC9, etc.) the iGPU is often `renderD129` and the hardcoded `D128` would have libva try to load the iHD driver against the NVIDIA render node — guaranteed failure. `encoder_caps` now reads `/sys/class/drm/<node>/device/uevent` to identify each render node's kernel driver and picks the right one per encoder (i915 for QSV, i915 / amdgpu / radeon for VAAPI; never NVIDIA). Falls back to `/dev/dri/renderD128` only if detection fails entirely (preserves single-GPU-host behaviour).
- `/api/stats/encoder-caps` response now includes `qsv_render_node` and `vaapi_render_node` fields so the UI / debugging can show which `/dev/dri/renderD*` will be used for each encoder.

## [0.3.89] — 2026-04-30

### Fixed
- Final fix for the QSV "MFX_ERR_INCOMPATIBLE_VIDEO_PARAM (-17)" saga: both Docker images now build **vpl-gpu-rt** (Intel's modern oneVPL GPU runtime, also called `libmfx-gen1`) from source. Stock Debian 12 / Ubuntu 22.04 only ship the legacy `libmfx1` MediaSDK runtime, which rejects libva-2.22 VADisplays with -17. With `libmfx-gen.so.1.2` installed, the `libvpl2` dispatcher routes through the modern runtime and `hevc_qsv` works against current libva + iHD drivers. Adds ~3 min to image build; ~12 MB final-image impact. Build toolchain (`cmake`, `meson`, `ninja`, dev headers) purged after compile.

## [0.3.88] — 2026-04-30

### Fixed
- VAAPI failing with `libva.so.2: undefined symbol vaMapBuffer2` (libva ABI mismatch — BtbN n7.x ffmpeg expects libva ≥ 2.20, Debian 12 / Ubuntu 22.04 stock provides 2.14–2.17). Both Docker images now build libva 2.22.0 from source as part of the image layer and replace the system `libva.so.2` with it. libva 2.x is ABI-stable, so the existing iHD / mesa-va / i965 drivers (compiled against 2.17) continue to work against 2.22 without rebuilding. Build adds ~30 s to image creation; build toolchain (build-essential, meson, ninja, libdrm-dev) is purged after compile so final image size impact is negligible.

## [0.3.87] — 2026-04-29

### Fixed
- QSV encode failing with `device failed (-17)` (`MFX_ERR_INCOMPATIBLE_VIDEO_PARAM`) on Linux + iHD systems where ffmpeg's auto-init couldn't get a hardware device handle. ffmpeg command builder now does the two-step Linux QSV init: create a VAAPI device pinned to `/dev/dri/renderD128`, then create a QSV context that adopts it (`qsv=qsv@va`). Standard Intel-on-Linux pattern.
- Documented the VAAPI `libva.so.2: undefined symbol vaMapBuffer2` failure for users on Debian 12 / Ubuntu 22.04 (system libva 2.14–2.17 vs the BtbN ffmpeg's libva 2.20+ ABI expectation). Workaround in `docs/installation.md`: use QSV instead, or build with `--build-arg FFMPEG_BUILD=n6.1`. Bundling a newer libva in the image is on the roadmap.

## [0.3.86] — 2026-04-28

### Added
- Settings → Connections → TMDB section gets two new buttons for retroactively re-running poster auto-resolution: **Re-resolve placeholders** (cheap retry on entries that previously failed) and **Re-resolve all auto-matched** (with confirm dialog — wipes every TMDB/Plex auto-resolved entry and re-fetches from scratch). Manual fixes are always preserved. Useful after the resolver-logic improvements in v0.3.81–v0.3.85 — apply the new logic to entries cached by older code without manually clicking through each one.

## [0.3.85] — 2026-04-28

### Added
- Media-ID detection (TMDB / TVDB / IMDb) now recognises file-level tagging in addition to folder-level. When a folder name carries no ID, `parse_folder_name` walks the files inside and uses the first ID it finds. The Scanner type-filter classifier searches the full file path the same way.
- Bracket-less and curly-brace ID forms now also recognised: `tt1234567` (bare, ≥7 digits), `tvdb-12345` / `tmdb-12345` (bare with separator), `{tmdb-12345}` (Plex), `[tvdbid-12345]` / `[tmdbid-12345]` (Jellyfin) — alongside the existing `[ttN]` / `[tvdb-N]` / `[tmdb-N]`.

## [0.3.84] — 2026-04-28

### Fixed
- `hevc_qsv` failing with `Error creating a MFX session: -9` on hosts that have a working iHD VA-API driver. The QSV encoder requires Intel's oneVPL / MediaSDK runtime in addition to iHD; v0.3.67 only baked iHD. Both Docker images now also install `libvpl2` (oneVPL dispatcher) and `libmfx1` (legacy MediaSDK runtime, ships the HEVC encoder hardware module). VAAPI was always a working fallback for users on the affected versions — added a docs note pointing at it.

## [0.3.83] — 2026-04-28

### Fixed
- TMDB title-search resolver no longer silently picks a wrong-year match when the user's folder has a year. Old order ran "exact title + exact year" → "exact title (any year)" → "partial title + exact year"; the middle pass would happily admit the 2006 *See No Evil* when the user asked for 2014, even though the 2014 sequel ("See No Evil 2") would have matched the year-aware partial pass that ran *next*. Reordered to year-aware partial-match before any year-blind pass; if no year-aware pass matches, the resolver returns a placeholder rather than fabricating a wrong-year result. Added a ±1-year fuzzy pass for metadata drift.
- Cases this fixes: *See No Evil (2014)* now resolves to "See No Evil 2" (2014) instead of "See No Evil" (2006); *Odyssey (2025)* now resolves to "The Odyssey" (2025) via partial-title + exact-year matching.
- Manual "Fix poster match" search re-ranker mirrors the same priority order so the modal's first card matches what auto would pick.

## [0.3.82] — 2026-04-28

### Fixed
- TMDB resolution and the manual "Fix poster match" search now also use the containing media-dir's label as a media-type hint when the folder name has no bracket ID. A "Movies"-labelled directory's folders no longer accidentally match same-titled TV shows during auto-resolution, and vice versa. Bracket IDs (`[ttN]`/`[tvdb-N]`/`[tmdb-N]`) still take precedence when present; "Other" / unset labels stay unconstrained.
- Auto-resolution's `media_type` backfill now uses the dir-label as a final fallback when TMDB title-search returns nothing — so a movie in a `Movies`-labelled dir gets `media_type=movie` even with zero TMDB metadata.

## [0.3.81] — 2026-04-28

### Fixed
- "Fix poster match" modal now uses bracket IDs from the folder name (`[ttN]`/`[tvdb-N]`/`[tmdb-N]`) to fetch the exact TMDB record and pin it as the first result. Pre-v0.3.81 the modal was title-search only, so an obscure-but-correct match could fail to surface even when the IMDb ID was sitting right there in the folder name.
- Manual search now also filters candidates to the right media_type when the bracket tells us (movies for `[ttN]`/`[tmdb-N]`, TV for `[tvdb-N]`) — no more TV shows mixed in when fixing a movie.
- Title-search candidates re-ranked: exact title + exact year matches sort first regardless of TMDB's popularity ranking.
- Manual poster override now also writes the TMDB-authoritative `original_language` to `scan_results.native_language` for every file in the folder, so audio-cleanup rules that key off native language pick up the corrected value automatically.

### Added
- Folder-name parser now recognises Radarr 5+ default `[tmdb-N]` token alongside the existing `[ttN]` and `[tvdb-N]`.

## [0.3.80] — 2026-04-28

### Added
- "Cleanup only — no video conversion" checkbox in the Add-to-queue modal. Runs only the audio/sub cleanup pass (track removal, native-language reorder, codec transcode) on the original file. Mutually exclusive with **Force re-encode**.

## [0.3.79] — 2026-04-28

### Fixed
- TV Shows / Movies / Other filters in the Scanner grid did nothing — applying or removing them returned the same set (regression from v0.3.76 when the type filter was moved out of SQL push-down). The tree endpoint's hand-rolled per-filter loop didn't have a case for the type filters, so they passed through silently. Now wired in.

## [0.3.78] — 2026-04-28

### Added
- Scanner filter pills persist across page navigations and browser restarts (localStorage). The existing **Clear** pill resets to "all".

## [0.3.77] — 2026-04-28

### Fixed
- Movies type filter now also matches `[tmdb-N]` bracket tokens (Radarr 5+ default), in addition to the legacy `[tt…]` (IMDb) form. No rescan needed — classification runs at read time.

## [0.3.76] — 2026-04-28

### Fixed
- Type filters (Movies / TV Shows / Other) showed 0 for users whose folders aren't Sonarr/Radarr-style with `[tvdb-N]` / `[ttN]` brackets — every file fell through to "Other" because the classifier ignored the directory labels set in Settings → Directories. Now combines bracket markers (still win when present, most specific) with the containing media-dir's user-set label as the fallback.

## [0.3.75] — 2026-04-28

### Fixed
- "Regenerate API key" button on Settings → System → Authentication did nothing on plain-HTTP LAN access (the client-side `crypto.randomUUID()` it relied on is undefined outside a secure context). Now generates server-side via `secrets.token_hex` and persists atomically — works in any browser context and takes effect immediately.

## [0.3.74] — 2026-04-28

### Fixed
- Multi-arch CPU image build (the v0.3.67 → v0.3.73 saga) finally diagnosed and fixed: `python:3.11-slim-bookworm` uses the DEB822 sources format with `Signed-By:` set, so dropping a second `.list` for the same `bookworm` repo without a Signed-By directive made apt fail with `Conflicting values set for option Signed-By`. Now edits the existing `debian.sources` to add `non-free` and `non-free-firmware` to the existing `Components:` line instead of adding a parallel sources file. Verified the install end-to-end locally before pushing.

## [0.3.73] — 2026-04-28

### Fixed
- Frontend `tsc -b` build failed with TS1005 / TS1381 because a JSX comment in `SettingsPage.tsx` contained `qsv_*/` — `*/` inside a JSX comment terminates the block early. Reworded.
- arm64 leg of the multi-arch CPU image still failing on apt-get exit 100. Reverted the arm64 build's apt step to its pre-v0.3.67 minimal install (curl + xz-utils only) — VA-API packages now ship only on amd64. arm64 hosts rarely have AMD/Intel GPUs reachable anyway; users on those edge cases still get libx265 + (theoretically) NVENC if they pull the `:nvenc` image (which is amd64-only).

## [0.3.72] — 2026-04-28

### Fixed
- arm64 leg of the multi-arch CPU image build still failing on the apt-get step (v0.3.71 gated the Intel-only packages but kept the non-free repo enabled for both arches). Moved the non-free repo enablement inside the amd64 conditional so the arm64 build never touches non-free metadata. Added `set -x` to surface which command fails in future build logs.

## [0.3.71] — 2026-04-28

### Fixed
- Multi-arch CI build failing on the arm64 leg of the CPU image since v0.3.67 (`intel-media-va-driver-non-free` and `i965-va-driver` are AMD64-only in Debian; the apt-get step now only requests them when `TARGETARCH=amd64`). arm64 builds keep the arch-agnostic VA-API runtime (libva, mesa-va-drivers, vainfo) so AMD GPU users on arm64 still get VAAPI.

## [0.3.70] — 2026-04-28

### Added
- Dispatcher capability gating: QSV and VAAPI jobs only schedule on nodes that advertise the matching encoder capability (no NVENC↔QSV translation — those are vendor-specific hardware paths).
- README and `docs/installation.md` now have an "Intel/AMD GPU support (experimental)" section with the compose passthrough snippet, verification steps, and troubleshooting for the most common `vainfo` failures. Help wanted from anyone who can run it end-to-end.

## [0.3.69] — 2026-04-28

### Added
- Estimate modal and rule editor encoder pickers now include Intel QSV and VAAPI options when the host supports them.
- When a combined (convert + cleanup) encode is discarded for being larger than the source, the audio/sub cleanup is now retried as a follow-up audio-only job — the cleanup the user wanted gets applied to the original instead of being silently lost.
- Worker nodes now advertise QSV and VAAPI alongside NVENC / libx265 in the capabilities list.

### Changed
- Encoded-but-larger files are no longer kept "for the cleanup's sake" — they're discarded and the cleanup is requeued separately. Net result: same cleanup, smaller file.

## [0.3.68] — 2026-04-28

### Added
- Settings → Encoding now exposes Intel QSV and Intel/AMD VAAPI as encoder options (auto-detected; only shown when the host can run them). Per-encoder preset and quality controls follow the NVENC / libx265 pattern. Compose-passthrough hint and a "Re-detect" button included.

## [0.3.67] — 2026-04-28

### Added
- Foundation for Intel QSV and Intel/AMD VAAPI hardware encoding — VA-API runtime baked into both Docker images, encoder detection, ffmpeg command builder, settings defaults, completed-job report labels. Settings UI / rule overrides / multi-node advertisement land in v0.3.68 and v0.3.69.

## [0.3.66] — 2026-04-28

### Fixed
- "Update available" modal now shows the actual new release notes from GitHub instead of re-rendering your installed CHANGELOG.md (which only goes up to your installed version).
- Modal force-refreshes the version check on open so the "latest is vX.Y.Z" header reflects the freshest GitHub data, not a 30-min-stale cache value.
- "LATEST" badge now lights up on the entry whose version actually matches the upstream latest, instead of always tagging the topmost local entry.

## [0.3.65] — 2026-04-28

### Fixed
- Fresh-install Docker containers now land on the setup wizard instead of a login screen with no obvious key (auth starts disabled; loud `[SECURITY]` banner prompts you to enable it in Settings before exposing the port).

## [0.3.64] — 2026-04-27

### Added
- Scanner now updates live when the watcher discovers new files — the NEW filter (and the rest of the file tree) refreshes without you having to navigate away and back.

## [0.3.63] — 2026-04-27

### Fixed
- Add-to-queue toast no longer says "all already queued" when new items were actually added (`cursor.lastrowid` is `None` after `executemany` per Python sqlite3 — read `MAX(id)` after the insert instead).

### Performance
- First-time poster resolution for a batch of new items now runs 8 paths in parallel instead of one-at-a-time, cutting initial render of ~30 new items from 30+ s to a few seconds.

## [0.3.62] — 2026-04-27

### Fixed
- "Update available" button no longer disappears on the local-network URL when it shows on the remote URL — `/stats/version` is now `Cache-Control: no-store` on both server and client.

## [0.3.61] — 2026-04-27

### Fixed
- Bulk-added items now land in the queue in alphabetical order by file path so episodes group by show/season instead of arriving in random order.

## [0.3.60] — 2026-04-27

### Fixed
- "No items added" toast appearing after the bulk add even when items were successfully queued (regression from v0.3.57's executemany refactor).
- Toast now says "All N items were already in the queue" when every selection was a dup, and "Added N (M already queued)" when some were and some weren't.

## [0.3.59] — 2026-04-27

### Documentation
- Trimmed recent changelog entries to one-liners and adopted that style going forward.

## [0.3.58] — 2026-04-27

### Documentation
- Updated the VMAF analysis settings copy to match reality.

## [0.3.57] — 2026-04-27

### Added
- Loading overlay while adding many items to the queue.

### Fixed
- Bulk queue add is now much faster.

## [0.3.56] — 2026-04-27

### Fixed
- TMDB matching now honors `[tvdb-N]`/`[tt…]` IDs even when the show has no poster on TMDB.
- Title-search fallback no longer runs when an explicit ID is present, preventing wrong-show guesses.

## [0.3.55] — 2026-04-27

### Removed
- Disabled the subtitle-prestrip pre-pass that caused a long wait before encoding multi-sub files.

### Added
- Completed-job report now shows the original-vs-encoded comparison for "ignored — encode was larger" outcomes.

## [0.3.54] — 2026-04-26

### Fixed
- Removed trailing `0` after the VMAF tier label in the completed-job report.

## [0.3.53] — 2026-04-26

### Fixed
- Hidden `Scan=off` media directories from the Scanner dropdown.

## [0.3.52] — 2026-04-25

### Documentation
- Documented the NZBGet/SABnzbd setup prerequisites in the Settings UI and `docs/rules-and-automation.md`.

## [0.3.51] — 2026-04-26

### Fixed
- API error toasts now show the backend's actual reason instead of `API error: 400`.

## [0.3.50] — 2026-04-26

### Fixed
- "+ Add" on Settings → Media directories now shows an error toast on failure instead of doing nothing.

## [0.3.49] — 2026-04-26

### Added
- Per-media-dir "Scan" toggle — webhook-eligible without the scanner crawling it (for NZBGet/SABnzbd landing zones).

## [0.3.48] — 2026-04-26

### Fixed
- **Renaming section's "Save" button moved to the left** to match every other section in Settings. Encoding, audio, lossless, etc. all use `alignSelf: "flex-start"` for their save buttons; only `RenamingSettings.tsx` had `justifyContent: "flex-end"`. Now consistent.

## [0.3.47] — 2026-04-26

### Fixed
- **Completed-job report showed `x265 (NVENC)` instead of `h265 (NVENC)`.** The codec label in the expanded job details was hardcoded as `x265` regardless of the encoder, even though v0.3.30's rename rule already distinguished between them: libx265 → `x265` (the specific encoder), NVENC → `h265` (the codec spec, encoder-agnostic). The same rule now applies to the report so the on-screen label matches the renamed output filename.

## [0.3.46] — 2026-04-26

### Fixed
- **Conversion failure on files with orphan VobSub `.sub` external subtitles** (`ffmpeg exited with code 254`, `[vobsub @ ...] Unable to open <name>.sub as MPEG subtitles` followed by `Error opening input file <name>.idx: No such file or directory`). VobSub external subs are a paired format — `.idx` (index/metadata) + `.sub` (bitmap data) — and ffmpeg's vobsub demuxer auto-resolves the partner from disk. If only one half of the pair exists, the demuxer fails and the whole encode aborts. `detect_external_subtitles` was including every `.sub` and `.idx` it found, so an orphan crashed the job. Now: `.sub` files are represented via their `.idx` partner (ffmpeg picks up the `.sub` from the same stem), and an orphan `.sub` *or* orphan `.idx` is skipped with a clear log line. Plain text-format `.sub` files (subviewer) are also skipped — rare in the wild compared to vobsub, and skipping one text track is much less harmful than failing the entire encode.

## [0.3.45] — 2026-04-25

### Fixed
- **Settings → Encoding → Parallel jobs now syncs to the local node's `max_jobs`.** Pre-v0.3.45 the two settings represented the same thing (capacity for the in-process worker queue) but lived in separate DB rows, with the per-node value silently winning. Changing the global slider from the Settings page didn't propagate, so users editing parallel jobs there saw their change ignored at runtime. Both sides now stay in sync: changing the global slider on Settings → Encoding updates the local node's `max_jobs`, and changing the local node's max from Nodes → Settings updates the global setting. Remote nodes are still configured per-node — they reflect per-host hardware.

## [0.3.37–0.3.44] — 2026-04-25

### Progress-reporting overhaul (eight iterations, several reverts)

Long debugging chain to fix progress bars stalling on certain WEBDLs (Brotherhood, Borgen, Breathless). Recorded as a single entry rather than eight because most of the intermediate releases were misdiagnoses that got rolled back when they didn't help.

**Net effect vs v0.3.36 — what shipped and stayed:**

- **Frame-counter fallback in `parse_ffmpeg_progress`** (added v0.3.43, finalized v0.3.44). The actual root cause: ffmpeg's `time=` field reflects the muxer's *committed-output* position, which on some files stalls behind the encoder for the entire encode (most commonly when `-c:a copy` passes through audio with non-monotonic PTS that the muxer can't commit). The parser was time-only and ignored `frame=`, so when the muxer's clock was stuck or `N/A`, progress was stuck even though the encoder was happily producing frames. Now parses both fields every progress line and uses whichever yields *higher* progress — `frame=` is always honest, `time=` can lag arbitrarily. Confirmed in the field: same Borgen file went from "stuck at 6.43% with fps climbing to 397" to smooth advancement.

- **Pre-strip pass for files with ≥6 subtitle removals** (v0.3.39). Two-pass workflow: a fast `-c copy` remux drops unwanted subs first, then the main encode runs on a clean 5-7 stream file. Originally diagnosed as the cause of the stall (it wasn't — the parser was) but kept because it's independently useful for the genuine "32+ subtitle streams in a WEBDL" case where the muxer's per-stream interleave queue does fill up.

- **`backend.scanner.probe_file`** now exposes `video_fps` so the converter can compute total expected frames as the divisor for the parser's frame-count fallback.

**Reverted along the way** — kept here for archaeology since several were active in published images:

- `-fflags +flush_packets` (added v0.3.37, removed v0.3.38) — forced per-packet flushes, ~20% throughput cost.
- `-max_muxing_queue_size 9999` (added v0.3.37, removed v0.3.42) — bigger muxer queue weakened ffmpeg's natural back-pressure between encoder and muxer.
- Fire-and-forget DB writes via `asyncio.create_task` in `progress_cb` (added v0.3.40, removed v0.3.41) — same back-pressure problem; removed the await that mediated concurrent NVENC sessions politely sharing the GPU.

**Lessons noted for next time:** when only *some* files stall, the cause is usually in parsing/reporting, not the encoder. A single-job-at-a-time test is the cleanest way to rule out concurrency before chasing GPU contention or I/O hypotheses. Files where `frame=` advances but `time=` parks behind it are surprisingly common in WEBDL → `-c:a copy` flows.

## [0.3.36] — 2026-04-25

### Fixed
- **Per-job progress bars stuck for ~60s at a time, then jumping in big increments — even after the v0.3.35 WebSocket fix.** Inverting the ETA formula on stuck jobs showed both jobs' last DB-persisted progress was always ~57 seconds old simultaneously, while ffmpeg was happily burning ~380% CPU on each. Diagnosis: every ffmpeg progress line triggered an `aiosqlite.connect → UPDATE → commit → close` cycle for that job's row in `jobs`. Under contention from any other transaction holding the WAL write lock (some 60-second periodic loop in the codebase), all four progress writers (2 jobs × 2 lines/sec) queued behind it, blocked the converter's progress callback, and back-pressured ffmpeg's stderr buffer until the lock released and the queued events flushed in a burst. Fix: decouple DB persistence from live-UI updates. WebSocket broadcast keeps firing on every progress line (already throttled to 500ms per job server-side); the DB write is now throttled to once every 3 seconds per job, with a guaranteed flush on terminal progress (≥99.99) so the persisted final value is never off. Same throttle applied to the remote-worker `report_progress` HTTP path (2-second interval) so busy nodes don't flood the server. Smoke-tested: 25 WS broadcasts vs 5 DB writes over 12 seconds, terminal flush guaranteed.

## [0.3.35] — 2026-04-25

### Fixed
- **Progress bars stuck for minutes, then jumping in big increments.** WebSocket `broadcast()` was awaiting `send_json` *serially* for each connected client. Any slow / half-dead client (background browser tab, mobile on weak signal, Tailscale tunnel with packet loss, stale connection from a tab that didn't close cleanly) blocked every other client for as long as that one connection took to time out at the TCP layer. While blocked, every job's progress callback queued behind it; when the slow connection finally drained, the queued events flushed at once, manifesting as a progress bar jumping from e.g. 2% to 26% after several minutes of standstill. Fix: send to all connections in parallel via `asyncio.gather`, with a 2-second per-connection timeout. A sluggish client gets dropped after 2 seconds and the rest of the broadcasts complete uninterrupted. Smoke-tested with one 10-second-stalled connection alongside two healthy ones — the broadcast now returns in 2.0s (was 10s) and the healthy clients receive every message.

## [0.3.34] — 2026-04-25

### Fixed
- **Watcher log spam from AppleDouble companion files.** On Mac-formatted volumes (HFS+/APFS shared via SMB/AFP), every `.mkv` has a sibling `._<name>.mkv` resource fork that carries the same extension but contains HFS metadata, not video. The watcher walk used to include them, ffprobe rightly failed on them, and `[WATCHER] Skipped: 0 ignored, 200 probe failed, 0 AV1` would fire every cycle. Watcher's directory walk now skips dotfiles (`name.startswith(".")`), matching `scanner.py`'s pre-existing filter. Files already cached in the in-memory `_probe_failures` set fall out naturally on the next cycle since they're no longer in `disk_files`.
- **`[WATCHER] Pre-filtered: …` log deduplicated.** A stable backlog (e.g., 600 always-failing files plus zero new content) used to repeat the exact same numbers in the log every 5 minutes — non-actionable noise. Now only emits when the `(ignored, probe_failures, to_process)` tuple changes since last cycle.

## [0.3.33] — 2026-04-25

### Fixed
- **Dropdown arrows missing on Activity / Logs / Schedule pages and a few modals.** Inline `style={{ background: "..." }}` shorthand on `<select>` elements was wiping the global `background-image: <chevron>` rule from `theme.css`, so the carat indicator never rendered. Switched the affected callsites to `backgroundColor:` instead so the global chevron survives. Same root cause as the v0.3.22 checkbox-checkmark fix.
- **Type=Other media directories no longer trigger TMDB lookups.** When you add a folder and pick "Other" from the type dropdown, the scanner / watcher / metadata-refresh / poster-resolution paths now skip TMDB matching for files inside it. Previously a folder of home videos labelled "Other" would still get matched against TMDB's catalogue, producing spurious posters and original-language tags. New helper `backend.media_paths.is_other_typed_dir(path)` is the single gate; case-insensitive on the label.

## [0.3.32] — 2026-04-25

VMAF measurement reliability + activity log readability.

### Fixed
- **VMAF "bimodal desync" measurement bug.** libvmaf occasionally desynced its frame-pair iteration partway through the 30-second analysis window — half the frames scored ~100, half scored ~0, the recorded mean landed somewhere in between (e.g. 39.5 or 61.6) and a visually-fine encode was reported as "Poor". Diagnosis: see `min=0.0 max=100.0` in the converter log. Fix: detect the bimodal signature (min < 20 ∧ max ≥ 90) and re-run VMAF at an alternate seek (66% / 33% of duration, ≥60s away from the primary). Take the higher of the two scores. If every pass came back bimodal, persist the score but flag the new `jobs.vmaf_uncertain` column so the UI can surface a ⚠ glyph next to the score and a tooltip explaining "measurement-suspect — encode is almost certainly visually fine."
- **eac3 (Dolby Digital Plus) decoder warnings** (`expacc N is out-of-range`, `error decoding the audio block`) added to the health-check benign allow-list. These trip on streaming-service rips (HBO Max / Apple TV+ / etc.) but the audio plays fine in any real player. Files that previously got flagged "Corrupt (quick)" purely on these messages are now classified "warnings" and stay healthy for queue/auto-ignore.

### Added
- **Re-measure suspect VMAF scores** button in Settings → Encoding → VMAF. Iterates completed jobs whose recorded score landed below the "Excellent" tier or got flagged uncertain, and re-runs VMAF (with the same bimodal-aware retry path used for fresh encodes). Skips jobs whose original pre-rename source no longer exists on disk (typical when "delete original after conversion" is on). Live progress streams over the WebSocket; existing 30+ bad scores can be cleaned up without re-encoding anything.
- **Activity log + History tab now colour-code outcomes** rather than always-green:
    - `Health check: corrupt` → red, `warnings` → amber, `healthy` → green.
    - `VMAF: <score>` → green / amber / red based on the canonical 3-tier table; uncertain measurements get amber regardless of the underlying score.
- **Canonical 3-tier VMAF table everywhere** (FilterBar, JobListItem, EstimateModal, FileDetail, DashboardPage donut, EventTimeline, SettingsPage threshold). Excellent (93+) → green, Good (87–93) → amber, Poor (<87) → red. Backend mirrors the same cuts in `backend/queue.py`, `backend/test_encode.py`, `backend/routes/stats.py`. The previous "Fair" tier (80–87) was inconsistent across components — folded into Poor. `frontend/src/utils/vmaf.ts` is the new single source of truth.

### Changed
- `convert_file`'s VMAF block extracted into `_run_libvmaf_pass()` and `remeasure_vmaf()` helpers in `backend/converter.py`. Cuts ~150 lines of inline ffmpeg-spawning duplication and lets the remeasure endpoint share the exact same filter pipeline + bimodal-detection logic as fresh encodes.
- Cross-check (SSIM/PSNR) now runs against the same window that produced the chosen VMAF score, not always the primary seek — so a rescued retry-window score is sanity-checked at *its* window, not the bimodal one.

## [0.3.31] — 2026-04-24

Follow-up release cleaning up rough edges from the v0.3.30 migration.

### Added
- **Path mappings editor in the Node Settings modal.** Admin-editable override that takes precedence over the worker's `PATH_MAPPINGS` env var. Translation stays server-side so no worker restart is needed — change a mapping, save, next job dispatch uses the new value. The worker's env-var mappings are still shown in the modal for reference, and clearing the override reverts to them.
- **`SHRINKERR_DISABLE_NODE_TOKENS=true` escape hatch** for heterogeneous upgrades. When set on the server, per-node token enforcement is bypassed entirely, letting a v0.3.31 server talk to pre-v0.3.30 workers that haven't been updated yet. Prints a loud `[SECURITY] WARNING` on every startup so it can't silently stay on past the migration.
- **Diagnostic logs in server output** when a worker sends a `/api/nodes/*` call with no `X-Node-Token` but the server has one on file (`[NODES] 401 for node 'X': server has a stored token but the request sent no X-Node-Token...`). Surfaces the pre-v0.3.30-worker-vs-v0.3.30-server mismatch from the server side, so admins don't have to tail worker logs to diagnose it.

### Changed
- **Settings → Metadata APIs** now shows the green "TMDB is already connected" banner when using either the bundled key or a user-configured key. Previously only the bundled case got the banner, so admins who'd saved their own key saw no visible change in v0.3.30. Banner subtext differs per source.
- **docs/remote-workers.md** — path mappings section rewritten to cover the new UI override, the `PATH_MAPPINGS` env var fallback, and their precedence. Authentication section adds an "Upgrading server before workers" subsection documenting the escape hatch.

## [0.3.30] — 2026-04-23

### Security

Closes the last deferred item from the v0.3.28/0.3.29 hardening pass.

#### Added
- **Per-node worker tokens.** Remote workers now carry a per-node auth secret on top of the shared `X-Api-Key`. On first heartbeat the server generates a token with `secrets.token_hex(24)`, persists it in the `worker_nodes` table, and returns it in the response body. The worker writes it to `/app/data/worker_token` (mode 0600) and sends it on every subsequent call as `X-Node-Token`. The server compares with `hmac.compare_digest` and returns 401 on mismatch. Even if the shared API key leaks, an attacker who registers a fresh node can't impersonate an existing one.
- **Admin rotation** (Nodes → [node] → Settings → **Rotate token**): invalidates the stored token immediately. The worker drops its cached copy on the next 401 and re-bootstraps on its next heartbeat — no worker restart needed.
- `docs/remote-workers.md` documents the bootstrap + rotation flow; `docs/security.md` moves per-node tokens out of "deferred" into shipped defences.

#### Fixed
- `GET /api/nodes` no longer returns the `token` column to the frontend. The read surface now exposes a `has_token` boolean + `token_issued_at` ISO timestamp instead — the token itself never leaves the server.

### Changed
- **Encoder-aware rename.** Files encoded with NVENC now rename to `*.h265.*` instead of `*.x265.*` — `x265` is a specific libx265 binary, `h265` (a.k.a. HEVC) is the codec. libx265 jobs keep the `x265` tag. The scan dedup logic considers both siblings so existing `x265`-named NVENC outputs are still recognised on rescan. `rename_x264_to_x265` is kept as a back-compat alias.
- **Settings → Video → Conversion Guide** now has full libx265 preset + CRF tables and a recommended-combinations table alongside the existing NVENC ones, so CPU-only users see matching guidance. Expanded the tips section with NVENC-vs-libx265 quality equivalence, preset scaling, and CRF semantics.
- **Settings → Metadata APIs** shows a green "TMDB is already connected" banner when the bundled key is active, so users on fresh installs see that posters / native-language detection work out of the box and the TMDB input is strictly optional polish.

## [0.3.29] — 2026-04-23

### Security

Phases 2 + 3 of the security hardening pass. New [`docs/security.md`](docs/security.md) documents the threat model and a hardening checklist.

#### Fixed
- **Passwords** now hashed with bcrypt (cost 12). Legacy SHA-256 hashes from older installs are transparently upgraded on first successful login.
- **Secret comparisons** (API key, password hash, session signature) all use `hmac.compare_digest` — no more timing oracles.
- **Session signing** fails closed when `session_secret` is empty; the old code fell back to a literal `"default-secret"` constant that made every un-configured install's sessions forgeable. Startup now auto-generates `session_secret` on any DB that's missing it, not only on fresh installs.
- **Login rate-limited** to 8 attempts/minute/IP.
- **`post_conversion_script` setting** refuses to save a non-empty value when `auth_enabled=false`. Changing this setting runs arbitrary commands after every encode — now it requires the password-auth gate, not just an API key.
- **SSRF protection** on user-configured outbound URLs (Plex, Sonarr, Radarr, Discord webhook, generic webhook). Link-local (`169.254.0.0/16` — covers AWS / Azure / GCP / Alibaba metadata endpoints), IPv6 link-local, and IPv6 site-local ranges are rejected at save time.
- **Session cookies** set `Secure` flag when the request arrived over HTTPS (detected via scheme + `X-Forwarded-Proto`).
- **Settings export** now strips every secret row (`api_key`, `session_secret`, `auth_password_hash`, integration API keys, SMTP password, path-tokened URLs). Previously a leaked export file handed over every stored credential.
- **`/api/settings/browse`** refuses to list the filesystem root or any system directory (`/etc`, `/root`, `/proc`, `/sys`, `/boot`, `/dev`). The old picker could be used as an unauthenticated filesystem enumerator before v0.3.28's auth middleware fixes; now it's locked regardless of auth state.
- **LIKE search patterns** escape `%` and `_` metacharacters with `ESCAPE '\\'`. Stops user-supplied search strings from enumerating scan_results via wildcard patterns.
- **Symlink guards** on rename / backup write destinations. Refuses to follow a pre-existing symlink at the target path — closes the window where an attacker with write access to the backup folder could redirect the rename.
- **TMDB API key** passed as `params={...}` rather than interpolated into the URL string — httpx exception messages no longer carry the raw key.
- **python-multipart bumped** to 0.0.18 (CVE-2024-53981 DoS).
- **`.env` / `.env.*`** added to `.dockerignore` so local secrets never leak into image layers.

#### Added
- **Baseline security headers** on every response: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Content-Security-Policy: frame-ancestors 'none'`, `Referrer-Policy: strict-origin-when-cross-origin`.
- **`backend/ssrf_guard.py`** — reusable URL validator; can also block RFC 1918 private ranges when `block_private=True` for cloud deployments.
- **`docs/security.md`** — threat model, list of in-app defences, hardening checklist for production deployments.

#### Remaining (tracked for the next release)
- **Per-node worker tokens.** Shipped in [0.3.30].

## [0.3.28] — 2026-04-23

### Security

Phase 1 of a security hardening pass — closes the most severe findings from the internal audit. No breaking changes for existing installs; a few previously permissive defaults tighten up on fresh installs.

#### Fixed
- Auth middleware no longer fails **open** when the settings DB read raises — returns 503. A transient SQLite lock could previously disable auth for the whole process.
- Auth middleware now enforces when a non-empty `api_key` is configured, independent of the `auth_enabled` flag. The old behaviour gated only when password auth was toggled on, so setting a key without flipping the toggle left the app wide open.
- `api_key` is masked (`****xxxx`) in `/api/settings/encoding` GET, matching every other stored secret. Dedicated `GET /api/settings/api-key` returns the unmasked key on demand for the Settings → System page and the copy-to-clipboard button.
- Integration endpoints (`/api/webhooks/*`, `/api/nodes/*`, `/api/settings/backup/{download,restore}`, `/api/settings/nzbget-config`, `/api/settings/{nzbget,sabnzbd}-script`) always require an API key — even when `auth_enabled=false`. Previously a LAN-exposed install handed out RCE-adjacent primitives to anyone who could reach port 6680.
- `/api/settings/dirs` POST now validates the path: must be absolute, must be an existing directory, must not be the filesystem root or under `/etc`, `/root`, `/proc`, `/sys`, `/boot`, `/dev`, `/app/data`. Stops an attacker bypassing every downstream containment check by adding `"/"` as a media directory.
- `backup_folder` setting validated the same way. Stops the conversion pipeline from being coerced into renaming originals into privileged directories.
- `/api/scan/delete-file` containment check rewritten with `Path.resolve()` + `os.path.commonpath` — the old `startswith` check was defeatable by `"/media/../etc/hostname"` (literally starts with `/media/`).
- `/api/webhooks/{scan,queue}` and `/api/jobs/add-by-path` now verify every supplied path resolves inside a configured media directory before running ffprobe/ffmpeg.

#### Added
- Fresh installs auto-generate a strong `api_key` + `session_secret` and enable password auth on first startup. The generated key is printed once, prominently, to the container logs.
- Existing installs with both `api_key=""` and `auth_enabled=false` now get a loud `[SECURITY]` warning banner on every startup so the operator knows they're running unauthenticated.

## [0.3.27] — 2026-04-23

### Changed
- Setup wizard: reordered to Add directories → Scan library → Customize setup (optional) → Start converting, now that the bundled TMDB key means scanning gives posters + native-language detection on the first run without any prior configuration.
- Setup wizard: renamed the "Add connections" step to "Customize your setup" — reframes it as optional polish (linking Plex / Jellyfin / Sonarr / Radarr, encoder tuning, your own TMDB key) rather than a required connections step.
- Installation doc updated to match the new step order and to explain bundled-vs-own-TMDB-key trade-offs.

## [0.3.26] — 2026-04-23

### Changed
- Settings → Metadata APIs reframed now that TMDB ships with a bundled key. When a bundled key is active the copy explains TMDB already works and the input is labeled optional; the connection indicator distinguishes "using bundled key" vs "using your key".

## [0.3.25] — 2026-04-23

### Added
- TMDB non-commercial API key now baked into the published images (`:latest` / `:nvenc` / `:edge` / `:edge-nvenc`). Fresh installs get poster artwork and native-language detection without the user having to register with TMDB first — user-saved keys in Settings still win. Key comes from the `TMDB_API_KEY` GitHub secret at build time via a `--build-arg` into both Dockerfiles; local self-builds without the secret behave as before.
- TMDB attribution in Settings → Support, per TMDB's non-commercial API terms of use.

## [0.3.24] — 2026-04-23

### Changed
- Setup wizard step order: Add directories → **Add connections** → Scan library → Start converting. TMDB connection now comes before scanning so posters and native-language detection are populated on the first scan instead of missing until the next full rescan.

### Added
- `SHRINKERR_TMDB_API_KEY` environment variable — acts as a bundled fallback TMDB key when no user key is configured. Lets image maintainers (or self-builders) ship a non-commercial key so fresh installs get posters / metadata lookups without the user having to register with TMDB first. User-saved key always wins. `tmdb_key_source` is now returned on the settings GET so the UI can distinguish user-supplied vs bundled vs absent.

## [0.3.23] — 2026-04-23

### Added
- Support section in Settings with links to the documentation, GitHub repo, and issue tracker. Surfaces the new `/docs/` tree from inside the app so users don't have to go hunting for the README.

## [0.3.22] — 2026-04-23

### Fixed
- Checkmark finally renders on every checkbox (was missing in the Settings page and in the File tree). Two scoped selectors (`.settings-page input[type="checkbox"]` and `.poster-accordion input[type="checkbox"]:checked`) were setting `background:` shorthand at higher specificity than the base `:checked` rule, silently clearing the SVG tick image. Removed the scoped background overrides — base rule now styles every checkbox uniformly.

## [0.3.21] — 2026-04-23

### Fixed
- Checked checkboxes in light mode now show their tick. The old `::after` rotated-border checkmark was brittle; replaced with an inline-SVG background image. Also fixed the light-mode `:checked` override using the `background` shorthand (which was clearing the SVG) in favour of `background-color`.

## [0.3.20] — 2026-04-23

### Changed
- Light mode overhauled. New palette tuned for WCAG AA contrast (muted text, accent and status colors darkened), buttons / filter pills / sort pills / job-type badges now render as light grey instead of stark white, codec badges use pale-tinted backgrounds with colored text instead of heavy solid blocks, and a safety rule catches components with hardcoded `color: white` inline so section labels no longer disappear. Logo wordmark swaps to a dark variant in light mode.

## [0.3.19] — 2026-04-23

### Added
- Symmetric "GPU fallback" preset + CQ fields in Settings → Video (libx265 section), matching the "CPU fallback" pair. Lets libx265-first users pin specific NVENC settings for when a GPU-capable worker picks up a libx265 job. Worker now also only forwards main NVENC defaults when `default_encoder` is nvenc — mirror of the libx265 side.

## [0.3.18] — 2026-04-23

### Added
- "CPU fallback" preset + CRF fields in Settings → Video (NVENC section). When set, they override the NVENC→libx265 translation for CPU workers — lets NVENC-first users pin a specific libx265 profile for CPU fallback without changing their primary encoder.

## [0.3.17] — 2026-04-23

### Fixed
- Server now only ships its `libx265_preset` / `libx265_crf` values to a remote worker when libx265 is the configured default encoder. NVENC-first servers were previously leaking the shipped hardcoded libx265 defaults (`medium / CRF 20`) to CPU workers, short-circuiting the NVENC→libx265 translation of the user's actual NVENC settings.

## [0.3.16] — 2026-04-23

### Fixed
- Queue page's "Starting…" placeholder cards no longer appear for paused / offline worker nodes. Capacity is now summed from nodes that can actually pick up work, instead of blindly using the global `parallel_jobs` setting.

## [0.3.15] — 2026-04-23

### Fixed
- Remote CPU worker translating an NVENC job with no per-job encoder settings now uses the server's global NVENC defaults (e.g. `p3 / CQ 27`) instead of the old hardcoded `p6 / CQ 20` fallback — the translated libx265 output matches the user's actual quality target.

## [0.3.14] — 2026-04-23

### Fixed
- "Add a remote worker" snippet on the Nodes page now references the published GHCR images (`:nvenc` for GPU, `:latest` for CPU) instead of the non-existent `shrinkerr:latest` local build tag, so the copy-paste command actually pulls something.

## [0.3.13] — 2026-04-23

### Changed
- Node settings → "NVENC ↔ libx265 comparison table" now reflects the quality-matched translation (CRF = CQ, presets capped at `slow`) so the UI matches the actual worker behaviour.

## [0.3.12] — 2026-04-23

### Changed
- NVENC→libx265 translation on CPU workers now targets similar perceptual quality instead of similar file size: CRF matches the NVENC CQ value 1:1, so libx265's extra per-bit efficiency shows up as a smaller file rather than a quality drop. A typical `p3 / CQ 27` job now runs as `libx265 veryfast / CRF 27`.

## [0.3.11] — 2026-04-23

### Fixed
- Remote CPU workers handed an NVENC job no longer pick catastrophic libx265 settings. The old translation mapped `nvenc p6 / CQ 20` to `libx265 slower / CRF 16` — a near-lossless preset 40× slower than `fast`. Workers now prefer the server's configured libx265 defaults, fall back to a conservative translation capped at `slow`, and use `CRF = CQ + 3` (matching libx265's higher per-bit efficiency, instead of the inverted sign the old code had).

## [0.3.10] — 2026-04-23

### Fixed
- VMAF analysis now handles filenames with apostrophes, spaces or brackets (e.g. "Grey's Anatomy - S01E01"). The derived log path was previously inlined raw into ffmpeg's `-filter_complex` and the apostrophe opened an unbalanced quoted region, so libvmaf exited non-zero and the score was silently dropped.

### Changed
- Remote worker nodes now honour the server's `vmaf_analysis_enabled` / `vmaf_min_score` settings (previously hardcoded off).
- VMAF failures are now surfaced on the Activity page with the ffmpeg error, not just the successful scores.
- Converter always logs its VMAF decision (`enabled=… raw setting=…`) and the exception traceback on failure, so "VMAF didn't run" is diagnosable from docker logs without rerunning.

## [0.3.9] — 2026-04-22

### Changed
- Default encoder is now auto-picked from detected hardware on first launch — CPU-only boxes land on libx265 instead of NVENC.
- Always-keep audio/subtitle languages and NZBGet/SABnzbd tags & categories no longer come pre-populated.
- Settings → Updates card now uses the logomark instead of the shrunk full logo.
- Scanner empty state no longer shows an endless "Loading files..." spinner on fresh installs.
- Setup wizard: larger logomark, reworded intro, square icon tiles, and Plex step broadened to "Add connections" (TMDB / Plex / Jellyfin / Sonarr / Radarr) deep-linking to Settings → Connections.
- Queue page's video-preset dropdown now follows the selected default encoder (libx265 preset / CRF vs NVENC preset / CQ).

### Fixed
- Dashboard no longer hangs on the loading spinner on fresh installs, so the setup wizard renders as intended.
- Loose files directly in a media root now each get their own poster card and are individually selectable, instead of being collapsed under the root folder.
- Estimate modal's "Auto" encoder now respects the saved default encoder — previously it always routed CPU/libx265 installs through the NVENC UI.
- libx265 preset override from the estimate modal is now actually applied to queued jobs (the field was being dropped).

## [0.3.8] — 2026-04-22

### Fixed
- Settings page no longer spawns a page-wide scrollbar on short viewports.

## [0.3.7] — 2026-04-22

### Changed
- README hero is now an animated WebP instead of a WebM video, so it autoplays on GitHub.

## [0.3.6] — 2026-04-22

### Fixed
- README hero video now renders for unauthenticated visitors (the previous URL was session-gated).

## [0.3.5] — 2026-04-22

### Fixed
- Attempted fix for the README hero video that didn't land (see 0.3.6).

## [0.3.4] — 2026-04-22

### Changed
- VMAF analysis is much faster on TV episodes — reverted to a 30-second sample now that 0.3.3's normalisation fixed the accuracy problem.

### Fixed
- VMAF progress bar no longer hangs at 100%; now shows fps + ETA during analysis.

## [0.3.3] — 2026-04-22

### Changed
- VMAF filter graph now normalises frame rate and colour range on both streams, so scores are accurate regardless of VFR/CFR mix or range-tag drift.

### Added
- SSIM + PSNR cross-check runs automatically on any VMAF score below 80, so you can tell a real quality regression from a VMAF measurement artefact (common on animation / flat-coloured content).

### Fixed
- VMAF no longer produces bimodal scores (e.g. sibling TV episodes scoring 49 and 96 at identical settings).
- History tab no longer labels VMAF-rejected jobs as "Converted (no savings)" — now reads "Kept original — VMAF below threshold".

## [0.3.2] — 2026-04-21

VMAF-focused release. Fixes three real-world VMAF bugs observed in
production (bimodal scores on sibling episodes, score/event lost on
rename, no in-app way to verify the score per file) and closes a
UX gap in the update-notification system so new releases surface on
running containers without a manual image pull.

### Changed
- File-detail **History** tab now always shows the VMAF score when the file has one in `scan_results`, synthesising an entry if the original VMAF file-event is missing (older conversions pre-dating the logging feature, or events logged against a pre-rename path). Makes it easy to spot-check individual files surfaced by the VMAF filters without opening the job's full encoding log.
- Update-available notification now surfaces on the running container within ~30 minutes of a new GitHub release, no manual `docker compose pull` required. Previously the server-side cache window was 6 hours AND there was no background refresher, so the "Update available" pill could take most of a day to appear — or never, if the container happened to check just before the release. Matches how Sonarr / Radarr / Plex advertise updates. The Settings → Updates "Check for updates" button now also bypasses the cache so a manual click always reflects live GitHub state.

### Fixed
- VMAF analysis: reported suspiciously low scores (e.g. 43 on visibly near-transparent encodes; back-to-back same-show episodes at 57.7 and 97.7) due to pixel-format or resolution mismatch between the reference and encoded streams inside the libvmaf filter graph. The filter now explicitly normalises both sides to 8-bit `yuv420p` and uses `scale2ref` so resolution drift can't silently break the comparison. Also caps on the shortest stream with `shortest=1` so a trailing-frame discrepancy no longer inflates error. Logs now include min / max / harmonic-mean alongside the mean score, and emit a "distribution looks bimodal" warning when a sub-80 mean coexists with a ≥90 max — a signature of measurement artefacts rather than genuine quality loss.
- VMAF score / event no longer lost on files whose name changes during conversion (e.g. `x264` → `x265` rename): the backend was writing the score + event against the pre-rename path, so the updated `scan_results` row and the file-history query — both keyed on the post-rename path — never saw them. Both writes now use the post-rename path.

## [0.3.1] — 2026-04-21

A small quality-of-life release: one visual polish item and three bug
fixes, including a real-world VMAF-threshold regression that slipped
through in 0.3.0.

### Changed
- "Update available" sidebar button now uses the designer-drawn gift icon from the Figma design-system file instead of a hand-rolled lucide-style placeholder.

### Fixed
- Scanner page: the "Advanced" search button disappeared when the filter panel was expanded. It now renders in both collapsed and expanded layouts so you can open the advanced-query panel regardless of filter state.
- Scanner page: clicking a poster card in the `Corrupt` filter view no longer shows "No files found" when the card reports a non-zero file count. Files flagged corrupt by the health check (rather than by an ffprobe failure) were missing from the file-list response due to a dropped field in the backend row-enrichment step.
- VMAF threshold rejection: the minimum-score setting in Settings → Video was being saved correctly but never read by the encoder at encode time, so encodes with scores far below the threshold (even 43 vs a threshold of 85) would be accepted. The threshold is now honoured on every encode.

## [0.3.0] — 2026-04-21

First public tagged release. Focus areas: multi-platform Docker images, GPU
detection that's actually honest about what the host can do, a real VMAF
threshold feature, and serious UI performance wins during encoding.

### Added
- **Multi-arch Docker images.** `shrinkerr:latest` and `:edge` now build for
  both `linux/amd64` and `linux/arm64` — run Shrinkerr on a Mac, Raspberry Pi,
  ARM cloud VM, Windows WSL2, or any x86 Linux host. Ships with ffmpeg n7.1
  (stable) or master (bleeding edge).
- **NVENC image variants** (`:nvenc`, `:edge-nvenc`). Separate x86_64-only
  lineage built on the CUDA base image for NVIDIA hosts that want hardware
  HEVC encoding. Documented driver requirements (525.60.13+ for `:nvenc`,
  570+ for `:edge-nvenc`) and the Monitor page surfaces your running driver
  so any mismatch is obvious.
- **VMAF minimum-score threshold.** Settings → Video → "Reject encodes below
  a minimum VMAF score". When enabled, any encode whose measured score is
  below the threshold is discarded and the original is kept. Rejected jobs
  get a distinct amber "VMAF rejected" badge on the Completed tab with the
  exact score and threshold in the expanded detail.
- **Monitor page encoding-capability strip.** Each node card now shows what
  the node can actually encode (NVENC ✓ / libx265 ✓) and, when NVENC is
  unavailable, a specific human-readable reason (missing GPU, old driver,
  ffmpeg build has no hevc_nvenc, etc.).
- **Driver version reporting.** Shows your NVIDIA driver version alongside
  the GPU name so you can correlate with the ffmpeg SDK's driver floor.
- **`runtime: nvidia` compose docs.** The portainer compose template now
  documents the Linux vs Windows/Docker-Desktop GPU-passthrough differences
  inline, with copy-pasteable instructions for both.
- **Build variants via `FFMPEG_BUILD` arg.** Power users can rebuild the
  image pinned to a specific BtbN release (`n7.1`, `n8.1`, `master`, …).
- **`scripts/build-images.sh`** — one command to build all four image tags
  locally, with optional `MULTIARCH=1` for buildx cross-compile builds.
- **`.github/workflows/build-images.yml`** — automatically publishes all
  four tags to GHCR on every push to `main` and on `v*` tag pushes.
- **Remote worker nodes** — run a second container on any host with
  `SHRINKERR_MODE=worker`, advertise its capabilities (nvenc / libx265),
  and jobs get dispatched to it with capability-aware routing.
- **Autoplaying hero video in the README** — five-screen UI tour that
  loops seamlessly.

### Changed
- **Rebrand from Squeezarr to Shrinkerr.** All user-facing strings, DB
  filename (`squeezarr.db` → `shrinkerr.db` with transparent startup
  migration), backup folder name (`.squeezarr_backup` → `.shrinkerr_backup`
  with fallback reads), environment variable prefix (`SQUEEZARR_*` →
  `SHRINKERR_*` with fallback parsing), session cookie, download filenames,
  and notification subject lines. Backward-compat shims everywhere so
  existing deployments upgrade with zero config changes.
- **Default ffmpeg pinned to BtbN n7.1** (NVENC SDK 12.2, driver 525.60.13+)
  instead of rolling `master`. Covers a much wider driver range out of
  the box. Override via `--build-arg FFMPEG_BUILD=master` for bleeding edge.
- **README rewrite** with a proper features matrix, platform compatibility
  table, workflow walkthroughs, environment variable reference, and
  troubleshooting guide.
- **Apache 2.0 license** added.

### Fixed
- **NVENC falsely detected on CPU-only hosts.** A bug in the detection code
  let `hevc_nvenc` pass the capability check on machines with no NVIDIA GPU
  at all (macOS in particular). Detection now requires `nvidia-smi` to
  succeed *before* even attempting the NVENC test encode, and trusts ffmpeg's
  return code rather than parsing stderr for failure strings.
- **Queue page at 116% CPU + 1.9 GB RAM in Chrome during active encoding.**
  Four compounding issues: a document-wide `MutationObserver`, un-throttled
  WebSocket progress broadcasts, missing `React.memo` on list rows, and
  never-paused polling. Fixed all four; typical idle Queue page is now in
  the single-digit CPU range.
- **Dashboard page at 60% CPU during encoding.** Similar pattern: every
  WebSocket progress tick forced the four Recharts SVG surfaces to redraw
  from scratch. Extracted the live-status card into a memoized child,
  memoized `chartData`, and added visibility-aware polling.
- **VMAF score missing on half of concurrent encodes.** Two jobs running in
  parallel on files that shared a 20-character filename prefix (same-series
  TV episodes, same-franchise movies) both wrote libvmaf output to the
  same `/tmp/shrinkerr_vmaf/*_vmaf.json` path, clobbering each other. Now
  suffixed with a UUID fragment — zero collisions possible.
- **"Output file missing or empty after conversion" false failures** on
  flaky NFS / SMB mounts. Added a retry loop with directory-scan fallback
  for late-landed temp files, and clear diagnostic output when the source
  is intact so a failed job doesn't trigger downstream NZBGet/Sonarr
  cascades that blocklist the release.
- **NZBGet post-processing script exiting with code 1 on unhandled Python
  exceptions.** Wrapped `main()` in a try/except that exits `POSTPROCESS_NONE`
  instead — prevents NZBGet from marking a healthy download as broken.
- **NZBGet script download endpoint 404.** Endpoint was pointing at a
  non-existent `nzbget-extension/Squeezarr/main.py` path with the wrong
  placeholder tokens. Now correctly serves the real `Shrinkerr.py` template
  with matching `__SHRINKERR_URL__` / `__SHRINKERR_API_KEY__` substitutions.
- **`runtime: nvidia` missing from production compose** caused NVENC
  passthrough to silently no-op on many Linux hosts even when the Container
  Toolkit was correctly installed. Compose templates now document both
  `runtime: nvidia` AND `deploy.resources.reservations.devices` as the
  belt-and-suspenders Linux pattern.
- **Scanner "Quick check" and "Thorough check" buttons collapsed into one
  "Health check" dropdown** — same two modes, less button clutter.

### Security
- No user-facing security fixes in this release.

---

[0.3.51]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.51
[0.3.50]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.50
[0.3.49]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.49
[0.3.48]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.48
[0.3.47]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.47
[0.3.46]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.46
[0.3.45]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.45
[0.3.37–0.3.44]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.44
[0.3.36]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.36
[0.3.35]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.35
[0.3.34]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.34
[0.3.33]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.33
[0.3.32]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.32
[0.3.31]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.31
[0.3.30]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.30
[0.3.29]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.29
[0.3.28]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.28
[0.3.27]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.27
[0.3.26]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.26
[0.3.25]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.25
[0.3.24]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.24
[0.3.23]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.23
[0.3.22]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.22
[0.3.21]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.21
[0.3.20]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.20
[0.3.19]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.19
[0.3.18]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.18
[0.3.17]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.17
[0.3.16]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.16
[0.3.15]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.15
[0.3.14]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.14
[0.3.13]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.13
[0.3.12]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.12
[0.3.11]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.11
[0.3.10]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.10
[0.3.9]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.9
[0.3.8]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.8
[0.3.7]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.7
[0.3.6]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.6
[0.3.5]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.5
[0.3.4]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.4
[0.3.3]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.3
[0.3.2]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.2
[0.3.1]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.1
[0.3.0]: https://github.com/I-IAL9000/shrinkerr/releases/tag/v0.3.0
