# Sound card mixer controls in Django Admin

The page of a sound card shows the controls that `amixer` reports, and since r0199 treats each by what it can do:

| Control | Shown as | Written with |
|---|---|---|
| Playback switch | On / Off | `on`, `off` |
| Capture switch | On / Off | `cap`, `nocap` |
| Both switches in one | two fields | each with its own words |
| Level | 0 to 100% | the percentage; the card takes its nearest step, and the page says which |
| Choice | list | the item's name |
| Read-only, such as a sync status | text | never |

**Saving** writes only the controls you changed, one after the other, and reads each back. What is stored is what the card then says. A refused change, or one the card
did not take, is named on the page and in System Events, and stays a difference: save again to try again. One refusal does not stop the others. A card that is missing, busy or has
become another card gets nothing.

Through r0198, a capture switch was sent the playback words, which the card refuses; read-only controls were written too; and the refused value was stored as if it
had been applied, so a later save saw no change and did not try again. The page shows what the card
says, not the stored value.

**Limits.** A control with both a level and a switch offers the level only. 48V, Direct Monitor and routing are ordinary controls here: changing them acts at once, also on the air.
