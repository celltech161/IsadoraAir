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
  not shown.
* **One rule for the picker and for saving (corrections D6.1).** A file is
  eligible when its canonical target (every symlink resolved) is a regular
  file inside a permitted folder with a supported audio extension of its own;
  the name of a link pointing at it never decides. The picker offers exactly
  what saving accepts, and a new or changed Filepath is **saved as that
  canonical target**, not as the link, so retargeting a link later cannot move
  a saved cart outside the permitted folders. A cart whose existing Filepath
  is left unchanged saves as before, even if that path is elsewhere, so older
  carts keep working.
* The FX Cart upload folder is always a permitted folder (shown as "FX Cart
  uploads" when it lies outside the configured folders), so a file the upload
  area stores is always one the form accepts.
* **Large folders (corrections D6.2).** A listing examines at most 2,000
  folder entries and shows at most 1,000 matches. The filter is applied by
  name before anything is resolved. When a folder is too large to examine at
  once the picker says so (and, with a filter, that other matching files may
  exist) instead of implying the folder is empty; open a subfolder, narrow the
  filter, or type the path.
* No database or playout engine change: the engine still plays the saved
  Filepath.

The permitted folders can be overridden with the `FX_CART_BROWSE_ROOTS`
setting (a list of `(key, label, path)`); the default is the two folders
above.
