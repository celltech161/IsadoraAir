# Acceptance at a station: refresh, import, conversion, reconciliation

For an operator who may manage Tracks, after the release that contains this work is installed. **None of these steps is required on the day of
installation, and none treats the whole Library.** The installation itself has its own guide, written with the release.

Use Tracks that nobody edits meanwhile. Listen to the program during steps 1, 2 and 6. If it suffers, press *Pause* and report it.

## Both stations

**1. One waveform.** Open a Track with an older waveform (Library reconciliation, *Integrity evidence*, Condition *Older waveform*). Write down all
eight cue points, their locks, Ready to Air and the approval. Press **Refresh Waveform**. It says *Waveform refreshed … Cue points were not
changed.* Reload: every value is as before, empty ones too.

**2. A few waveforms.** In *Integrity evidence*, tick three Tracks, set 3 files and 10 minutes, **Refresh the selected waveforms**. *Pause*, then
*Continue*. At the end they no longer have the condition *Older waveform*. Those that could not be refreshed are listed with the reason.

**3. A Track on a deck.** Load a Track that is **not** about to air, and press Refresh Waveform. It waits and says why. Eject it; the refresh
follows within some minutes.

**4. An unregistered file.** *Files and duplicates*, *Unregistered file*, **Import Track…** on one that you know. The preview shows its tags, format and the
Category of its folder. Correct what is wrong and import. The entry disappears without a scan, the new Track is **not** Ready to Air, and Media
Upload History lists it as *Library Reconciliation*. After its analysis, listen, set the cue points as usual, and approve it. The file has not
moved. If all unregistered files are unwanted, only open a preview and press *Cancel*.

**5. The import command,** only where it is used. Run it once more on a folder whose files are all Tracks already:

```bash
cd /opt/isadoraair && ./venv/bin/python -B manage.py import_songs --dry-run /path/of/one/category
```

It ends without errors and changes nothing.

**5a. A WAV,** if one is at hand that you may import. Upload it in the browser. Within some minutes the same Track has a FLAC, a waveform and its cue points, and
the WAV is gone. A 32-bit or floating-point WAV stays as it is, and the Track says why. Do not make a disk full or stop a service to test more.

**5b. A replaced file: read this before importing over existing Tracks.** If the file of a Track was exchanged outside the Library and `import_songs` runs over
it, the Track is no longer Ready to Air, and *Media review* lists it under *Replaced file*. It cannot be accepted, or made Ready to Air anywhere else, until its new
audio has been analyzed. The panel says so; if the analysis failed, click *Analyze this file now*. Then listen, check the cue points, and accept it there with Ready to
Air. Hours that are already built still contain the Track: hold it if it must not play there. Other tags alone change nothing. After re-encoding many files, do not import them all at once: every one of them would go off air until accepted.

**6. A scan.** *Run reconciliation* names each phase, what is done of how much, the hash allowance and the time since it began. The numbers move
every few seconds; while one very large file is read, the gigabytes move.

**7. An expired sign-in.** During that scan, sign out in a second tab (or let the sign-in of the service in front of the station run out). The page
keeps the last progress, says that the sign-in has expired, and offers *Sign in again*. After signing in there, the first tab goes on by itself.

**8. The ordinary work.** Upload one song in the browser: it is analyzed as before. The next nightly backup succeeds.

**Do not run `fix_unknown_artists --apply` for the sake of a test.** If it is needed, begin with `--limit 1`; its earlier Track and WAV stay, and
the new Track has the Ready to Air of the earlier one.

## KOGR

- It has two unregistered files: use them for step 4. If one is a WAV, its analysis converts it to FLAC, and removes the WAV once the FLAC is
  proven and analyzed. Keep a copy if the WAV itself matters.
- The host runs warm. Keep refreshes to 25 files or 15 minutes at first, and look at the processor temperature on the Monitoring page meanwhile. A
  single warning is no reason to stop; repeated ones are a reason to choose a smaller allowance.
- About thirty Tracks need media review. A refresh decides nothing about them.

## WRJE

- Many Tracks have an older waveform or are *Unknown*. **That is no sign of damage** and needs no hurry. Refresh Category by Category, at night, with
  50 files at first. Write down how long they took on the mechanical disk before choosing more.
- *Waveform contradicts Track*: a refresh does **not** correct these. It keeps the earlier waveform and names the two lengths. Listen; if the
  recording is the right one, use Reanalyze Track, else replace the file.
- *Audio missing or damaged* and *Strict decoding failed* belong into Media review, not into a refresh. Files that are already known as
  damaged are passed over.
- Step 6 matters most here: during the hashing of duplicates the page must no longer look frozen. A first scan with `--all-evidence` is not needed.
- If the analyzer still has Tracks waiting, a refresh of several Tracks waits behind them. That is intended.
