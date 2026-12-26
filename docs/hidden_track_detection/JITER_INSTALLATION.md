# Installing Jiter by hand

The protected updater does not install Python packages. It refuses a release whose `requirements.txt` changed
(`PYTHON_REQUIREMENTS_MANUAL`), also after the package has been installed, and that gate stays as it is. r0188 is therefore
installed by the operator, with [r0188_manual_install.sh](../releases/r0188_manual_install.sh) and the guide of the station:
[KOGR](../releases/r0188_installation_kogr.md), [WRJE](../releases/r0188_installation_wrje.md). Each station needs its own
authorization. The wheel and where it comes from: [r0188_dependencies.json](../releases/r0188_dependencies.json).

## Compared with r0161 (NumPy), the accepted precedent

| | r0161 | r0188 |
|---|---|---|
| Form | commands to paste | one program in four steps; every step repeats the checks |
| Baseline, branch, origin, clean checkout, owner, interpreter, platform | checked | the same |
| Commit, tree, manifest | commit and requirements digest checked | commit, tree, manifest and requirements digest checked |
| Release chain, signed policy, plan, fingerprint | looked up in the Update Center | derived by the installed release's own trusted planner and compared with the authorization |
| Wheel | official URL, SHA-256 checked, installed offline with `--require-hashes`, trial run first | the same |
| Package already there | reviewed by the operator, then `--force-reinstall` | the same files: left alone. Anything else: stop, nothing changed |
| Other packages, dependency findings | compared before and after | the same, all findings, also those of the station alone |
| Recovery checkpoint | operator records it | the backup's receipt must be of r0187 and less than 30 hours old, or the operator names a checkpoint |
| Other updates | operator checks | no active update job (checked again right before the change); a lock against a second run; analyzer and backup not running |
| Checkout and restart | two commands with checks in between | one command: the restart follows the checkout at once, sudo is asked for before |
| After it | checked by hand | `confirm` asks the Update Center's planner |

**Why no Update Center job can start meanwhile.** From r0187 every plan contains r0188 as soon as it is published, so the console offers
no install and the protected executor refuses with `MANUAL_PREREQUISITE` before it changes anything. A job from before is found by the check.

## Recovery

Jiter stays installed, whatever happens: r0187 does not use it, and a copy that was there before belongs to somebody else. Do not reset
the live checkout. A fault in r0188 itself is corrected by a following numbered release, through the Update Center as usual.
