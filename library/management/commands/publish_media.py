import json

from django.core.management.base import BaseCommand, CommandError

from library.services import media_publication


class Command(BaseCommand):
    help = (
        "Publish delivered audio over recurring Library files: validate every file first, then replace them "
        "all, or none. Built for the ingest scripts' shared delivery helpers. The last output line is JSON."
    )

    def add_arguments(self, parser):
        parser.add_argument("--item", nargs=2, action="append", default=[], metavar=("SOURCE", "DESTINATION"),
                            help="A finished local file and its path under LIBRARY_ROOT; repeat for each segment.")
        parser.add_argument("--program", default="",
                            help="The program being delivered, as reports and alerts should name it.")
        parser.add_argument("--recover", action="store_true",
                            help="Only finish interrupted publications (the analysis timer also does this).")

    def handle(self, *args, **options):
        if options["recover"]:
            self.stdout.write(json.dumps({"recovered": media_publication.recover_all()}))
            return
        if not options["item"]:
            raise CommandError("nothing to publish: give --item SOURCE DESTINATION")
        paths, program = [destination for _source, destination in options["item"]], options["program"]
        try:
            published = media_publication.publish(options["item"], program)
        except media_publication.PublicationFailed as exc:
            facts = media_publication.failure_facts(exc, paths, program)
            facts["notification"] = media_publication.report_failure(exc, facts, paths)
            self.stdout.write(json.dumps(facts))
            raise CommandError(f"{facts['segment']}: {facts['reason']}") from exc
        media_publication.report_success([media_publication.Path(item["path"]) for item in published], program)
        self.stdout.write(json.dumps({"published": True, "items": published}))
