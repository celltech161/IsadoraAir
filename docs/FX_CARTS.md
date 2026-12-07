# FX Carts: choosing a cart's audio file

FX Carts are configured in Django Admin (**Library › FX Carts**). A cart's
**Filepath** is the absolute path of the audio file it plays. The add and
change forms offer three ways to set it.

* **Browse Server (2.1-B Release D).** The button beside Filepath opens a
  picker that lists the permitted media folders on this server:
  * **FX Carts**: `/srv/isadoraair/carts/` (where uploads land);
  * **Music Library**: the station's `LIBRARY_ROOT`.

  It starts in the folder of the cart's current file when that file is inside
  a permitted folder, otherwise in the FX Carts folder, and says so when it
  falls back. You can move between folders, filter by name, and see only
  supported audio files (the Library importer's formats: aif, aiff, alac,
  flac, m4a, mp2, mp3, oga, ogg and wav). Choosing a file fills
  Filepath. Nothing is copied, moved or changed on disk; save the form as
  usual.
* **Drag-and-drop upload.** Unchanged: drop a file on the upload area and it
  is saved in `/srv/isadoraair/carts/` and fills Filepath.
* **Typing a path.** Unchanged, and validated on save.

## Rules enforced on save and in the picker

* The picker requires the FX Cart **change** or **add** permission (view-only
  Admin users cannot browse). It is a read-only listing.
* It lists only inside the permitted folders. `..`, absolute paths, NUL bytes
  and symlinks that lead out of a folder are refused. Hidden (dot) files are
  not shown. At most 1,000 entries are listed per folder.
* On save, a new or changed Filepath must be an absolute path to an existing
  audio file, of a supported type, that resolves inside a permitted folder (a
  symlink out of the folder is refused). A cart whose existing Filepath is
  left unchanged saves as before, even if that path is elsewhere, so older
  carts keep working.
* No database or playout engine change: the engine still plays the saved
  Filepath.

The permitted folders can be overridden with the `FX_CART_BROWSE_ROOTS`
setting (a list of `(key, label, path)`); the default is the two folders
above.
