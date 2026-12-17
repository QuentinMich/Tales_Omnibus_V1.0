"""
Envoie les fiches de la bible dans le site :
    env/Scripts/python.exe manage.py importer_bible "C:/…/Tales rangé"
    env/Scripts/python.exe manage.py importer_bible "C:/…/Tales rangé" --simulation

Toute la logique (et le format des fiches) est dans core/bible.py.
"""
from django.core.management.base import BaseCommand, CommandError

from core.bible import ImportImpossible, importer_bible


class Command(BaseCommand):
    help = "Importe les fiches .md de « 08 Pages du site » (et leurs images) dans le site."

    def add_arguments(self, parser):
        parser.add_argument("dossier", help="Le dossier qui contient « 08 Pages du site » et « 05 Images ».")
        parser.add_argument("--simulation", action="store_true",
                            help="Tout vérifier et tout afficher, sans rien changer.")

    def handle(self, *args, **options):
        try:
            resultat = importer_bible(options["dossier"], simulation=options["simulation"])
        except ImportImpossible as erreur:
            raise CommandError(str(erreur)) from erreur
        for ligne in resultat.compte_rendu:
            self.stdout.write(f"  {ligne}")
        for ligne in resultat.alertes:
            self.stdout.write(self.style.WARNING(f"  ! {ligne}"))
        if resultat.oubliees:
            self.stdout.write(self.style.WARNING(
                "  Pages du site absentes de la bible (laissées telles quelles) : " + ", ".join(resultat.oubliees)))
        self.stdout.write(f"  Paragraphes [MJ] laissés dans la bible : {resultat.secrets}")
        fin = "SIMULATION : rien n'a été modifié." if options["simulation"] else "Import terminé."
        self.stdout.write(self.style.SUCCESS(fin))
