# Installing Jiter by hand

The protected updater does not install Python packages. It refuses a release whose `requirements.txt` changed
(`PYTHON_REQUIREMENTS_MANUAL`), also after the package has been installed, and that gate stays as it is. r0161 (NumPy) is the
precedent. Each station needs its own authorization and does all of this itself. Not yet executed anywhere.

The package is one wheel, `jiter-0.21.0-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.whl`, SHA-256
`60c07388a4a4222a42d8b3dc9f003ef051436f546a7674ab85163c9e771cea9e`, without dependencies. It goes into the application's venv
only, never into the protected updater's. No other package may change; `install_jiter.sh` checks that.

`RELEASE` below stands for the full, separately authorized commit of the published release.

1. Check that no update job is running, the checkout is clean and at r0187 (`cdb637ee72e18db41d4f35fde56170a9d6012d2e`), and
   a current backup exists.
2. Install the package. The running program does not notice it.

   ```bash
   cd /opt/isadoraair && git fetch --no-tags origin main && git merge-base --is-ancestor RELEASE FETCH_HEAD && git show RELEASE:docs/hidden_track_detection/install_jiter.sh > ~/install_jiter.sh && bash ~/install_jiter.sh /opt/isadoraair ~/jiter-install-record
   ```

   The last line must say that jiter was installed and nothing else changed. Otherwise stop here: the station is still r0187.
3. Move the checkout to the release. There is no migration, static build, unit or protected runtime change.

   ```bash
   cd /opt/isadoraair && test -z "$(git status --porcelain)" && test "$(git rev-parse HEAD)" = cdb637ee72e18db41d4f35fde56170a9d6012d2e && git merge --ff-only RELEASE && ./venv/bin/python -B manage.py check && ./venv/bin/python -B manage.py migrate --check
   ```

4. Restart Gunicorn, at once: between steps 3 and 4 pages can answer 503. The audio engine is not restarted.

   ```bash
   sudo systemctl restart isadoraair-gunicorn
   ```

5. Check the release commit, the pages, that the engine's process has not changed, and one scan under Reports > Hidden Tracks.

## Recovery

If step 2 fails, remove the package with `/opt/isadoraair/venv/bin/python -m pip uninstall jiter`; r0187 never uses it. After
step 3 the release also works without Jiter, only slower: remove it the same way and restart Gunicorn. Do not reset the live
checkout; anything else is a later numbered release.
