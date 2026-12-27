import json

from django.core.management.base import BaseCommand, CommandError

from library.services import analyzer_admission, deliveries, media_publication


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
        parser.add_argument("--fetch-again", action="store_true",
                            help="The caller can fetch the audio again: after an integrity finding of the first copy it is "
                                 "asked to (code fetch_again), and the station's policy decides about the second.")
        parser.add_argument("--delivery", default="", metavar="TOKEN",
                            help="The earlier attempt this belongs to, as its answer named it.")
        parser.add_argument("--check", action="store_true",
                            help="Publish nothing: judge downloaded sources that the caller is going to edit or convert. The "
                                 "answer's delivery token goes to the publication.")
        parser.add_argument("--fetch-failed", default="", metavar="REASON",
                            help="With --delivery: the fresh copy could not be fetched. Reports the refusal.")
        parser.add_argument("--recover", action="store_true",
                            help="Only finish interrupted publications (the analysis timer also does this).")

    def handle(self, *args, **options):
        if options["recover"]:
            try:
                with analyzer_admission.admitted():
                    self.stdout.write(json.dumps({"recovered": media_publication.recover_all()}))
            except analyzer_admission.NotAdmitted as exc:
                raise CommandError(str(exc)) from exc
            return
        token, program = options["delivery"], options["program"]
        paths = [destination for _source, destination in options["item"]]
        admission = None
        try:
            if options["fetch_failed"]:
                failure, paths, program = deliveries.fetch_failed(token, options["fetch_failed"])
                raise failure
            if not options["item"]:
                raise CommandError("nothing to publish: give --item SOURCE DESTINATION")
            if options["check"]:
                self.stdout.write(json.dumps({"checked": True, **deliveries.check(
                    options["item"], program, can_fetch=options["fetch_again"], token=token)}))
                return
            admission = deliveries.Admission(program, can_fetch=options["fetch_again"], token=token)
            published = media_publication.publish(options["item"], program, admission=admission)
        except media_publication.PublicationFailed as exc:
            if not paths:
                raise CommandError(str(exc)) from exc
            if admission is not None:
                admission.failed(exc, paths)
            facts = media_publication.failure_facts(exc, paths, program)
            facts["outcome"] = deliveries.failure_outcome(exc)
            # The first finding is not reported yet: the fresh copy decides.
            if exc.code != deliveries.FETCH_AGAIN:
                facts["notification"] = media_publication.report_failure(exc, facts, paths)
            self.stdout.write(json.dumps(facts))
            raise CommandError(f"{facts['segment']}: {facts['reason']}") from exc
        done = [media_publication.Path(item["path"]) for item in published]
        media_publication.report_success(done, program)
        admission.published(done)
        self.stdout.write(json.dumps({"published": True, "items": published, **admission.outcome()}))
