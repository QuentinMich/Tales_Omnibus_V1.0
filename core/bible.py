"""
IMPORTER LA BIBLE : transformer des fichiers .md (une page par fichier) en
pages du site.

    manage.py importer_bible "chemin/vers/Tales rangé"
    manage.py importer_bible "chemin/vers/Tales rangé" --simulation

Le dossier donné contient :
  - « 08 Pages du site » : les fiches, une par fichier .md (sous-dossiers libres) ;
  - « 05 Images » : les images, que les fiches désignent par leur chemin.

Le format d'une fiche est expliqué dans « 08 Pages du site/LISEZ-MOI.md » :
un en-tête « clé: valeur » entre deux lignes « --- », puis le texte en
Markdown simple (## titres de section, **gras**, *italique*, listes « - »,
citations « > », images « ![légende](chemin) », encarts « :::enluminure »).

Trois règles, pour pouvoir relancer l'import sans crainte :
  1. PAS DE DOUBLON : une page déjà là (même type, même adresse au même
     endroit) est MISE À JOUR par une nouvelle révision. L'ancienne version
     reste dans l'historique de Wagtail.
  2. LES SECRETS RESTENT CHEZ LE MJ : un paragraphe qui commence par « [MJ] »
     n'est jamais importé, et une fiche « publier: non » reste en brouillon.
  3. TOUT OU RIEN : l'import est une transaction. Une erreur au milieu, et
     rien n'est modifié (pas de site à moitié importé).

Ce fichier ne connaît RIEN de la campagne : tout le contenu est dans les .md.
Le même outil sert donc à n'importe quel MJ, pour n'importe quel univers.
"""
import html
import re
from dataclasses import dataclass, field
from pathlib import Path

from django.core.files import File
from django.db import transaction
from taggit.models import Tag
from wagtail.images.models import Image
from wagtail.models import Collection

from campagnes.models import (
    Apparition, CampagnePage, CampagnesIndexPage, CartePage, ChronologiePage, EvenementPage, HeroPage, LieuPage,
)
from core.models import Categorie
from core.slugs import slug_lisible
from encyclopedie.models import EncyclopedieIndexPage, LorePage, PresenceEnCampagne

DOSSIER_PAGES = "08 Pages du site"
DOSSIER_IMAGES = "05 Images"
TAG_IMAGES = "bible"  # les images importées portent ce tag : on les retrouve sans doublon
OUI = {"oui", "o", "yes", "true", "1", "vrai"}
TYPES = ("lieu", "campagne", "carte", "chronologie", "evenement", "heros", "lore")  # ordre d'import

# Le dossier (collection Wagtail) d'une image, selon la fiche qui l'utilise en premier
DOSSIERS_PAR_TYPE = {
    "campagne": "Lieu/Paysage", "carte": "Lieu/Carte", "lieu": "Lieu/Paysage",
    "evenement": "Événement", "heros": "Personnage/Héros",
}
DOSSIERS_PAR_CATEGORIE = {  # pour le Lore : selon le début du chemin de catégorie
    "Personnage/PNJ": "Personnage/PNJ", "Personnage/Créature": "Personnage/Créature",
    "Personnage/Déité": "Personnage/Déité", "Divers/Objet": "Objet",
}


class ImportImpossible(Exception):
    """Une raison lisible d'arrêter l'import (affichée telle quelle)."""


# =========================================================== lecture des fiches
@dataclass
class Fiche:
    chemin: Path
    entete: dict
    texte: str

    @property
    def type(self):
        return self.entete.get("type", "")

    @property
    def titre(self):
        return self.entete.get("titre", "")

    def oui(self, cle, defaut=False):
        valeur = self.entete.get(cle)
        return defaut if valeur is None else valeur.lower() in OUI

    def liste(self, cle):
        return [morceau.strip() for morceau in self.entete.get(cle, "").split(",") if morceau.strip()]

    def nombres(self, cle):
        return [float(n) for n in self.liste(cle)]


def lire_fiche(chemin):
    """Sépare l'en-tête (« clé: valeur » entre deux ---) du texte."""
    contenu = chemin.read_text(encoding="utf-8").replace("\r\n", "\n")
    entete, texte = {}, contenu
    if contenu.startswith("---\n"):
        fin = contenu.find("\n---", 4)
        if fin == -1:
            raise ImportImpossible(f"{chemin.name} : l'en-tête n'a pas de ligne « --- » de fin.")
        for ligne in contenu[4:fin].splitlines():
            ligne = ligne.strip()
            if not ligne or ligne.startswith("#"):
                continue  # ligne vide ou commentaire
            cle, deux_points, valeur = ligne.partition(":")
            if deux_points:
                entete[cle.strip().lower()] = valeur.strip()
        texte = contenu[fin + 4:].lstrip("-").strip("\n")
    return Fiche(chemin, entete, texte)


def lire_les_fiches(dossier):
    fiches = [lire_fiche(chemin) for chemin in sorted(dossier.rglob("*.md")) if chemin.name != "LISEZ-MOI.md"]
    for fiche in fiches:
        if fiche.type not in TYPES:
            raise ImportImpossible(f"{fiche.chemin.name} : type « {fiche.type} » inconnu "
                                   f"(possibles : {', '.join(TYPES)}).")
        if not fiche.titre:
            raise ImportImpossible(f"{fiche.chemin.name} : il manque le titre.")
    # Tri STABLE par type : les lieux avant les cartes, les cartes avant les héros…
    return sorted(fiches, key=lambda f: TYPES.index(f.type))


# ======================================================= Markdown -> blocs Wagtail
def en_ligne(texte):
    """Le texte d'une ligne : échappé (< et & ne cassent rien), puis gras et italique."""
    texte = html.escape(texte, quote=False)
    texte = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", texte)
    return re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", texte)


def paragraphes_en_html(lignes):
    """Des lignes Markdown simples -> HTML (paragraphes, listes, h3, citations)."""
    morceaux, paragraphe, liste = [], [], []

    def fermer():
        if paragraphe:
            morceaux.append(f"<p>{en_ligne(' '.join(paragraphe))}</p>")
            paragraphe.clear()
        if liste:
            morceaux.append("<ul>" + "".join(f"<li>{en_ligne(item)}</li>" for item in liste) + "</ul>")
            liste.clear()

    for ligne in lignes:
        ligne = ligne.strip()
        if not ligne:
            fermer()
        elif ligne.startswith("- "):
            if paragraphe:
                fermer()
            liste.append(ligne[2:])
        elif ligne.startswith("### "):
            fermer()
            morceaux.append(f"<h3>{en_ligne(ligne[4:])}</h3>")
        elif ligne.startswith(">"):
            fermer()
            morceaux.append(f"<blockquote>{en_ligne(ligne.lstrip('> '))}</blockquote>")
        else:
            if liste:
                fermer()
            paragraphe.append(ligne)
    fermer()
    return "".join(morceaux)


def est_secret(paragraphe):
    """Un paragraphe « [MJ] … » (ou « > [MJ] … ») ne quitte jamais la bible."""
    return paragraphe.lstrip("> ").startswith("[MJ]")


@dataclass
class Morceau:
    """Un bout de texte découpé : du texte, une image ou une enluminure."""
    genre: str  # 'texte', 'citation', 'image', 'enluminure'
    lignes: list = field(default_factory=list)
    titre: str = ""  # la section (##) dans laquelle il se trouve
    valeur: str = ""  # chemin de l'image / ornement de l'enluminure
    legende: str = ""


def decouper(texte):
    """
    Découpe le texte d'une fiche en morceaux, dans l'ordre. Les paragraphes
    [MJ] disparaissent ICI, avant toute autre étape : impossible de les oublier.
    Renvoie (morceaux, nombre de paragraphes secrets retirés).
    """
    blocs = re.split(r"\n\s*\n", texte)  # un bloc = un paragraphe (séparé par une ligne vide)
    gardes = [b for b in blocs if not est_secret(b.strip())]
    secrets = len(blocs) - len(gardes)
    morceaux, titre, enluminure = [], "", None
    for ligne in "\n\n".join(gardes).split("\n"):
        brute = ligne.strip()
        if enluminure is not None:
            if brute == ":::":
                morceaux.append(enluminure)
                enluminure = None
            else:
                enluminure.lignes.append(ligne)
            continue
        if brute.startswith(":::enluminure"):
            enluminure = Morceau("enluminure", titre=titre, valeur=brute[len(":::enluminure"):].strip() or "lettrine")
        elif brute.startswith("## "):
            titre = brute[3:].strip()
            morceaux.append(Morceau("texte", titre=titre))
        elif (image := re.fullmatch(r"!\[(.*?)\]\((.+)\)", brute)):
            morceaux.append(Morceau("image", titre=titre, legende=image[1], valeur=image[2]))
        elif brute.startswith(">") and not titre:
            # Une citation AVANT le premier titre : un bloc du corps, pas l'accroche
            # (l'accroche n'a pas de citation dans l'éditeur de Wagtail)
            morceaux.append(Morceau("citation", lignes=[ligne]))
        else:
            if not morceaux or morceaux[-1].genre != "texte" or morceaux[-1].titre != titre:
                morceaux.append(Morceau("texte", titre=titre))
            morceaux[-1].lignes.append(ligne)
    if enluminure is not None:
        morceaux.append(enluminure)  # « ::: » de fin oublié : on garde le texte quand même
    return morceaux, secrets


# ================================================================== l'import
class Importeur:
    """Fait l'import, et tient le compte rendu de ce qu'il a fait."""

    def __init__(self, racine, simulation=False):
        self.racine = Path(racine)
        self.simulation = simulation
        self.compte_rendu = []
        self.alertes = []
        self.images = {}
        self.secrets = 0
        self.lieux = {}
        self.fiches = []
        self.touchees = set()
        self.oubliees = []

    # ------------------------------------------------------------- utilitaires
    def note(self, action, fiche, publiee):
        self.compte_rendu.append(f"{action} : {fiche.titre}" + ("" if publiee else " (BROUILLON, à publier dans l'admin)"))

    def alerte(self, fiche, message):
        self.alertes.append(f"{fiche.chemin.name} : {message}")

    def image(self, fiche, chemin, point_focal=None):
        """L'image d'un chemin de « 05 Images » (importée une seule fois), ou None."""
        if not chemin:
            return None
        fichier = (self.racine / DOSSIER_IMAGES / chemin).resolve()
        if not fichier.is_file():
            self.alerte(fiche, f"image introuvable : {chemin}")
            return None
        if self.simulation:
            return None  # on vérifie que le fichier existe, sans rien copier dans media/
        if fichier not in self.images:
            titre = fichier.stem
            image = Image.objects.filter(title=titre, tags__name=TAG_IMAGES).first()
            if image is None:
                with fichier.open("rb") as contenu:
                    image = Image(title=titre, collection=self.dossier_de(fiche))
                    image.file.save(fichier.name, File(contenu), save=False)
                    image.save()
                image.tags.add(TAG_IMAGES)
                self.compte_rendu.append(f"Image importée : {titre}")
            self.images[fichier] = image
        image = self.images[fichier]
        if point_focal and len(point_focal) == 4 and image.width and image.focal_point_x is None:
            # En % dans la fiche, en pixels pour Wagtail ; jamais par-dessus un réglage fait à la main
            x, y, largeur, hauteur = point_focal
            image.focal_point_x, image.focal_point_y = round(image.width * x / 100), round(image.height * y / 100)
            image.focal_point_width = round(image.width * largeur / 100)
            image.focal_point_height = round(image.height * hauteur / 100)
            image.save(update_fields=["focal_point_x", "focal_point_y", "focal_point_width", "focal_point_height"])
        return image

    def dossier_de(self, fiche):
        chemin = DOSSIERS_PAR_TYPE.get(fiche.type, "Site")
        categorie = fiche.entete.get("categorie", "")
        for debut, dossier in DOSSIERS_PAR_CATEGORIE.items():
            if categorie.startswith(debut):
                chemin = dossier
        courant = Collection.get_first_root_node()
        for nom in chemin.split("/"):
            courant = courant.get_children().filter(name=nom).first() or courant.add_child(name=nom)
        return courant

    def categorie(self, fiche):
        """« Personnage/Déité/Déité majeure » : retrouvée, ou créée avec ses parents."""
        chemin = fiche.entete.get("categorie")
        if not chemin:
            return None
        parent = None
        for nom in [n.strip() for n in chemin.split("/") if n.strip()]:
            categorie = Categorie.objects.filter(nom__iexact=nom, parent=parent).first()
            if categorie is None:
                categorie = Categorie.objects.create(nom=nom, parent=parent, ordre=Categorie.objects.count())
                self.compte_rendu.append(f"Catégorie créée : {chemin}")
            parent = categorie
        return parent

    def blocs(self, fiche, morceaux, intro_a_part=True):
        """
        Les morceaux -> (accroche, corps). L'accroche = le texte AVANT le premier
        titre ##. Tout le reste devient des blocs du StreamField : sections,
        images, enluminures, paragraphes.
        """
        intro, corps = "", []
        for morceau in morceaux:
            if morceau.genre == "image":
                image = self.image(fiche, morceau.valeur)
                if image:
                    corps.append(("image", {"image": image, "caption": morceau.legende,
                                            "alt_text": "", "position": "centre"}))
            elif morceau.genre == "citation":
                corps.append(("paragraph", paragraphes_en_html(morceau.lignes)))
            elif morceau.genre == "enluminure":
                ornement = morceau.valeur.replace("-sans-lettrine", "")
                if ornement not in ("lettrine", "marge", "cadre"):
                    self.alerte(fiche, f"ornement « {morceau.valeur} » inconnu, remplacé par « lettrine »")
                    ornement = "lettrine"
                corps.append(("enluminure", {"ornement": ornement, "texte": paragraphes_en_html(morceau.lignes),
                                             "lettrine": "sans-lettrine" not in morceau.valeur}))
            else:
                contenu = paragraphes_en_html(morceau.lignes)
                if not morceau.titre and intro_a_part:
                    intro += contenu
                elif morceau.titre and not any(b[0] == "section" and b[1]["titre"] == morceau.titre for b in corps):
                    corps.append(("section", {"titre": morceau.titre, "texte": contenu}))
                elif contenu:
                    corps.append(("paragraph", contenu))  # la suite d'une section, après une image
        # Une section sans texte (titre suivi d'une image) : on garde le titre, texte vide
        return intro, corps

    def enfant(self, parent, classe, titre):
        """La page de ce type et de cette adresse sous ce parent, ou None."""
        return classe.objects.child_of(parent).filter(slug=slug_lisible(titre)).first()

    def ecrire(self, fiche, parent, page, nouvelle, tags=None):
        """Crée ou met à jour la page, puis la publie (ou la laisse en brouillon)."""
        if tags is not None:
            page.tags.clear()
            page.tags.add(*tags)
        if nouvelle:
            page.live = False  # créée hors ligne : c'est la publication qui la met en ligne
            # Le slug tout de suite, comme le fera la publication : sans ça, un
            # BROUILLON au titre accentué garde « mélusine » et n'est plus
            # retrouvé au prochain import (doublon « mélusine-2 »)
            page.slug = slug_lisible(fiche.titre)
            parent.add_child(instance=page)
        revision = page.save_revision()
        publiee = fiche.oui("publier", defaut=True)
        if publiee:
            revision.publish()
            page.refresh_from_db()
        self.note("Créée" if nouvelle else "Mise à jour", fiche, publiee)
        self.touchees.add(page.pk)
        return page

    # ---------------------------------------------------------------- l'import
    def lancer(self):
        dossier = self.racine / DOSSIER_PAGES
        if not dossier.is_dir():
            raise ImportImpossible(f"Pas de dossier « {DOSSIER_PAGES} » dans {self.racine}.")
        self.fiches = lire_les_fiches(dossier)
        index = CampagnesIndexPage.objects.first()
        self.encyclopedie = EncyclopedieIndexPage.objects.first()
        if not index or not self.encyclopedie:
            raise ImportImpossible("Il faut d'abord les pages « Campagnes » et « Encyclopédie » "
                                   "(bouton « Créer la structure du site »).")
        self.index = index
        self.campagnes = {}
        with transaction.atomic():
            for fiche in self.fiches:
                getattr(self, f"importer_{fiche.type}")(fiche)
            # Les pages des campagnes importées qui ne sont PAS dans la bible :
            # on ne les touche pas, on les signale (des essais à supprimer ?)
            for campagne in self.campagnes.values():
                self.oubliees += [p.title for p in campagne.get_descendants().exclude(pk__in=self.touchees)]
            if self.simulation:
                transaction.set_rollback(True)  # on a tout vérifié ; on n'écrit rien
        return self

    def campagne_de(self, fiche):
        titre = fiche.entete.get("campagne") or next(
            (f.titre for f in self.fiches if f.type == "campagne"), None)
        if titre is None:
            raise ImportImpossible(f"{fiche.chemin.name} : quelle campagne ? (clé « campagne: »)")
        if titre not in self.campagnes:
            campagne = self.enfant(self.index, CampagnePage, titre)
            if campagne is None:
                raise ImportImpossible(f"{fiche.chemin.name} : la campagne « {titre} » n'existe pas.")
            self.campagnes[titre] = campagne
        return self.campagnes[titre]

    def lieu(self, fiche, titre):
        if not titre:
            return None
        lieu = self.lieux.get(titre) or LieuPage.objects.descendant_of(self.encyclopedie).filter(
            slug=slug_lisible(titre)).first()
        if lieu is None:
            self.alerte(fiche, f"lieu « {titre} » introuvable")
        return lieu

    def remplir_fiche(self, fiche, page, morceaux):
        """Ce qui est commun à toutes les fiches : titre, image, accroche, corps, catégorie."""
        page.title = fiche.titre
        intro, corps = self.blocs(fiche, morceaux)
        page.intro, page.body = intro, corps
        page.main_image = self.image(fiche, fiche.entete.get("image"), fiche.nombres("point_focal")) \
            or page.main_image
        if hasattr(page, "categorie"):
            page.categorie = self.categorie(fiche) or page.categorie
        if hasattr(page, "epinglee"):
            page.epinglee = fiche.oui("epinglee")

    def preparer(self, fiche, parent, classe):
        page = self.enfant(parent, classe, fiche.titre)
        morceaux, secrets = decouper(fiche.texte)
        self.secrets += secrets
        return (page or classe(), page is None, morceaux)

    # -- un importeur par type de fiche -------------------------------------
    def importer_lieu(self, fiche):
        page, nouvelle, morceaux = self.preparer(fiche, self.encyclopedie, LieuPage)
        if nouvelle:  # un lieu peut avoir été rangé ailleurs dans l'encyclopédie
            existante = LieuPage.objects.descendant_of(self.encyclopedie).filter(
                slug=slug_lisible(fiche.titre)).first()
            if existante:
                page, nouvelle = existante, False
        self.remplir_fiche(fiche, page, morceaux)
        page.couleur = fiche.entete.get("couleur", page.couleur or "")
        parent = self.encyclopedie if nouvelle else page.get_parent()
        self.lieux[fiche.titre] = self.ecrire(fiche, parent, page, nouvelle, fiche.liste("tags"))

    def importer_campagne(self, fiche):
        page, nouvelle, morceaux = self.preparer(fiche, self.index, CampagnePage)
        synopsis, corps = self.blocs(fiche, morceaux)
        page.title, page.synopsis, page.body = fiche.titre, synopsis, corps
        page.subtitle = fiche.entete.get("sous_titre", page.subtitle or "")
        page.status = fiche.entete.get("statut", page.status or "en_cours")
        page.card_description = fiche.entete.get("resume_carte", page.card_description or "")
        page.banner_image = self.image(fiche, fiche.entete.get("banniere"),
                                       fiche.nombres("point_focal")) or page.banner_image
        self.campagnes[fiche.titre] = self.ecrire(fiche, self.index, page, nouvelle)

    def importer_carte(self, fiche):
        campagne = self.campagne_de(fiche)
        page, nouvelle, morceaux = self.preparer(fiche, campagne, CartePage)
        page.title = fiche.titre
        page.intro, page.body = self.blocs(fiche, morceaux)
        page.main_image = self.image(fiche, fiche.entete.get("image")) or page.main_image
        if fiche.oui("principale"):
            page.is_main_map = True
            # Une seule carte principale par campagne : les autres perdent la case
            for autre in CartePage.objects.child_of(campagne).filter(is_main_map=True).exclude(pk=page.pk):
                autre.is_main_map = False
                autre.save_revision().publish()
                self.compte_rendu.append(f"N'est plus la carte principale : {autre.title}")
        # Les lieux qui disent « carte: <cette carte> » y sont posés
        # modelcluster : on travaille sur la LISTE des apparitions, puis on la rend à la page
        apparitions = list(page.apparitions.all())
        deja_la = {a.lieu_id: a for a in apparitions}
        for lieu_fiche in (f for f in self.fiches if f.type == "lieu" and f.entete.get("carte") == fiche.titre):
            lieu = self.lieux.get(lieu_fiche.titre)
            if lieu is None:
                continue
            position = lieu_fiche.nombres("position")
            apparition = deja_la.get(lieu.pk)
            if apparition is None:
                apparition = Apparition(lieu=lieu)
                apparitions.append(apparition)
            if len(position) == 2 and apparition.coord_x is None and not apparition.forme:
                apparition.coord_x, apparition.coord_y = position  # jamais par-dessus un placement à la main
            if "a_cette_epoque" in lieu_fiche.entete:
                apparition.a_cette_epoque = lieu_fiche.entete["a_cette_epoque"]
        page.apparitions = apparitions
        self.ecrire(fiche, campagne, page, nouvelle)

    def importer_chronologie(self, fiche):
        campagne = self.campagne_de(fiche)
        # Une campagne a UNE chronologie : on reprend celle qui existe, quel que soit son titre
        page = ChronologiePage.objects.child_of(campagne).first()
        nouvelle = page is None
        page = page or ChronologiePage()
        morceaux, secrets = decouper(fiche.texte)
        self.secrets += secrets
        page.title = fiche.titre
        page.intro, page.body = self.blocs(fiche, morceaux)
        page.systeme_datation = fiche.entete.get("datation", page.systeme_datation or "")
        self.chronologie = self.ecrire(fiche, campagne, page, nouvelle)

    def importer_evenement(self, fiche):
        chronologie = getattr(self, "chronologie", None) or ChronologiePage.objects.child_of(
            self.campagne_de(fiche)).first()
        if chronologie is None:
            raise ImportImpossible(f"{fiche.chemin.name} : la campagne n'a pas de chronologie.")
        page, nouvelle, morceaux = self.preparer(fiche, chronologie, EvenementPage)
        self.remplir_fiche(fiche, page, morceaux)
        page.date_affichage = fiche.entete.get("date", page.date_affichage or "")
        page.date_ordre = int(fiche.entete.get("ordre", page.date_ordre or 0))
        page.lieu = self.lieu(fiche, fiche.entete.get("lieu")) or page.lieu
        self.ecrire(fiche, chronologie, page, nouvelle, fiche.liste("tags"))

    def importer_heros(self, fiche):
        campagne = self.campagne_de(fiche)
        page, nouvelle, morceaux = self.preparer(fiche, campagne, HeroPage)
        self.remplir_fiche(fiche, page, morceaux)
        page.joueur_nom = fiche.entete.get("joueur", page.joueur_nom or "")
        page.joue_par = fiche.entete.get("joue_par", page.joue_par or "joueur")
        page.a_quitte_le_groupe = fiche.oui("a_quitte_le_groupe")
        page.lieu_origine = self.lieu(fiche, fiche.entete.get("lieu_origine")) or page.lieu_origine
        self.ecrire(fiche, campagne, page, nouvelle, fiche.liste("tags"))

    def importer_lore(self, fiche):
        page, nouvelle, morceaux = self.preparer(fiche, self.encyclopedie, LorePage)
        self.remplir_fiche(fiche, page, morceaux)
        texte = fiche.entete.get("dans_la_campagne")
        if texte is not None:
            campagne = self.campagne_de(fiche)
            presences = list(page.presences.all())
            presence = next((p for p in presences if p.campagne_id == campagne.pk), None)
            if presence is None:
                presences.append(PresenceEnCampagne(campagne=campagne, texte=texte))
            else:
                presence.texte = texte
            page.presences = presences
        parent = self.encyclopedie if nouvelle else page.get_parent()
        self.ecrire(fiche, parent, page, nouvelle, fiche.liste("tags"))


def importer_bible(racine, simulation=False):
    """Lance l'import ; renvoie l'importeur (son compte rendu et ses alertes)."""
    return Importeur(racine, simulation).lancer()
