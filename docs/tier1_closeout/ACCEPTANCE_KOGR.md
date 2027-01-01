# Acceptance at KOGR

For an operator who may manage Tracks, after the release is installed. The installation has its own guide, written with the release. **Nothing here scans,
analyzes or checks the whole Library.** Use audio that is not needed: a short song exported twice under names like `delete test 1`. Listen to the
program meanwhile.

1. **The setting is gone.** Django Admin, *Analysis Configuration* and a *Category* no longer offer an analysis backend. KOGR already used D4-P, so nothing
   changes in how Tracks are analyzed. A line `TRACK_ANALYSIS_BACKEND` in the `.env` file may stay.
2. **Upload.** Upload `delete test 1` and `delete test 2` in the browser. Within some minutes both have a waveform and cue points.
3. **Reanalyze.** On `delete test 1`, set Next Start by hand and approve it. Press *Reanalyze Track*. The approved cue point is unchanged.
4. **Refresh Waveform** on the same Track: all eight cue points are unchanged.
5. **Conversion,** if a 16- or 24-bit stereo WAV is at hand that you may import: upload it. The same Track becomes a FLAC, and the WAV is gone.
6. **A clean deletion.** At least two minutes after its last change, delete `delete test 1` on its page. You return to the Library. Neither the Track nor the file is there.
7. **A file that has just changed.** On `delete test 2`, change the comment and write the metadata to the file. Delete the Track at once. The page says that the file is still
   there, why, and that it is removed automatically. *Library reconciliation* lists it. It is gone from that list and from the disk after the next run of the
   background analyzer, within about half an hour.
8. **A Track in use.** Put any Track into a playlist and try to delete it: refused, with the name of the playlist. Take it out again.
9. **Several.** In the Library, select two more test Tracks and delete them. The panel shows totals, and a reason for each file that is not simply gone.
10. **An unregistered file.** Copy a test file into a Category folder, wait two minutes, and run a reconciliation. Under *Unregistered file* choose **Delete File…**, read the name, and
    confirm. The entry disappears without a new scan, and the file is gone. *System Events* names it. Delete nothing that you do not know.
11. **The program.** Console, automation and both streams run as before. The audio engine and the encoders were not restarted.
12. **The next nightly backup** succeeds, and the Update Center shows no held work.

The host runs warm; none of these steps needs more than a few minutes of processor time.
