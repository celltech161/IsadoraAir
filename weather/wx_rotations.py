"""Where the station's schedule plays a routine weather product."""
from library.models import PlaylistItem, RotationSlot


def using(product):
    """Names of the rotations and playlists that play ``product``, by its category or by its track."""
    track = {"track__category__code": product.category, "track__filepath__endswith": f"/{product.filename}"}
    slots = RotationSlot.objects.filter(category__code=product.category) | RotationSlot.objects.filter(**track)
    return ([f"rotation {name}" for name in sorted(set(slots.values_list("rotation__name", flat=True)))]
            + [f"playlist {name}" for name in sorted(set(
                PlaylistItem.objects.filter(**track).values_list("playlist__name", flat=True)))])


def sentence(product, used):
    shown = ", ".join(used[:5]) + (f" and {len(used) - 5} more" if len(used) > 5 else "")
    return f"{product.category} is still in {shown}. Remove it there, or its old audio keeps airing."
