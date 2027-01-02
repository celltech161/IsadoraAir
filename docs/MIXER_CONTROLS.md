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
| Not known whether it can be changed | text, with a note | never |

**What can be changed** is only what the card itself confirms (`amixer contents`, access `rw`). If the card does not give that list, if no entry of it is certainly the control's,
if its entries disagree, or if the control is inactive at the moment, the page shows the value and offers no change. The same holds for all controls if the card cannot be identified
in `/proc/asound/cards`.

**Saving** writes only the controls you changed, one after the other, and reads each back. What is stored is what the card then says. A refused change, or one the card
did not take, is named on the page and in System Events, and stays a difference: save again to try again. One refusal does not stop the others. A card that is missing or busy, has become
another card, cannot be identified, or whose controls can do other things than when the page was made gets nothing, and the page says so. The card is identified again before and after
each change.

Through r0198, a capture switch was sent the playback words, which the card refuses; read-only controls were written too; and the refused value was stored as if it
had been applied, so a later save saw no change and did not try again. The page shows what the card
says, not the stored value.

**Limits.** Two identical cards in the same USB port, one after the other, look the same. A control with both a level and a switch offers the level only. 48V, Direct Monitor and routing are ordinary controls here: changing them acts at once, also on the air.
