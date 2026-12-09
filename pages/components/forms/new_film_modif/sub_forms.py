"""Top-level forms of the film modification page.

`RootForm` draws the information common to every modification
(`ModifBaseInfoForm`), then the sub-form of the chosen kind: annealing,
ion beam etching, wet etching or lift-off (from the sub-packages of
this folder). Its `film_modif` attribute is the unsaved object graph
(the modification and all its parts) that `pages/new_film_modif.py`
saves.
"""

import streamlit as st

from pages.components.forms.base_classes import Form, PausePageRun
from pages.components.forms.new_film_modif.annealing.sub_forms import AnnealingForm
from pages.components.forms.new_film_modif.fields import MadeOnField, MadeAfterField, \
    MadeByField, CommentField, ModifTypeField
from pages.components.forms.new_film_modif.ion_beam_etching.sub_forms import \
    IonEtchingForm
from pages.components.forms.new_film_modif.lift_off.sub_forms import LiftOffForm
from pages.components.forms.new_film_modif.wet_etching.sub_forms import WetEtchingForm
from logic.constants import FILM_INIT_STATE, CookieKeys as Ck
from logic.cookie_init import new_controller
from logic.lab_modelization.db_enums import FilmModifType
from logic.lab_modelization.db_models import (
    FilmModification, Film, AnnealingStep)


class ModifBaseInfoForm(Form):
    """Type, date, author, position in the history and comment of a
    modification.

    When editing (`default_modif` given), the type is only shown: it
    cannot be changed.

    Attributes:
        modif_type: The chosen `FilmModifType`, or None.
        made_on: The date, or None.
        modif_number: Position the modification takes in the film's
            history (0 = first), or None. When a new modification is
            saved, the later ones shift up by one (see
            `FilmModification.save`); `pages/edit_film_modif.py`
            renumbers the others itself.
        previous_modif: The film's modification just before this one
            (not counting `default_modif` itself), or None.
        next_modif: The film's modification just after this one (idem),
            or None.
        made_by: The author's email address, or None.
        comment: The comment; `''` or None if empty.
    """

    def __init__(self, default_modif: FilmModification|None, film: Film):
        """Draw the common fields.

        Reads the "last email used" cookie (a small value the browser
        stores for the app between visits) to prefill the author.

        Args:
            default_modif: Existing modification to prefill from (edit
                pages), or None.
            film: The modified film.
        """
        if default_modif is None:
            modif_type_fld = ModifTypeField(form_default=None,
                                            db_default=None)
            modif_type = modif_type_fld.value
        else:
            modif_type_fld = None
            modif_type = default_modif.modif_type
            st.write(f'**Modification type:** {modif_type}')

        with st.container(horizontal=True):
            made_on_fld = MadeOnField(
                form_default=None,
                db_default=None if default_modif is None
                    else default_modif.made_on,
            )

            made_by_fld = MadeByField(
                form_default=new_controller().get(Ck.LAST_EMAIL_USED),
                db_default=default_modif.made_by_email
                    if default_modif else None,
            )

        # The film's other modifications, in order. `default_modif` is
        # left out: it is the one being edited.
        others = [m for m in film.ordered_modifs()
                  if default_modif is None or m.id != default_modif.id]

        if default_modif is None:
            made_after_db_default = None
        elif default_modif.modif_number == 0:
            made_after_db_default = FILM_INIT_STATE
        else:
            # Same pair as in `MadeAfterField.get_options`: the position
            # is the number of modifications before this one.
            position = default_modif.modif_number
            made_after_db_default = (position, others[position - 1].modif_type)
        made_after_fld = MadeAfterField(
            form_default=None,
            db_default=made_after_db_default,
            edited_modif_id=default_modif.id if default_modif else None,
        )

        if made_after_fld.value is None:
            current_modif_number = None
        else:
            # This field returns a couple (see field select box options).
            # Its first item is the number of modifications before this
            # one (0 for the initial state), i.e. the number it takes.
            current_modif_number, _ = made_after_fld.value

        # The neighbours in the history, to check the date against. A new
        # modification takes the place of the one it pushes forward.
        self.previous_modif = None
        self.next_modif = None
        if current_modif_number is not None:
            if current_modif_number > 0:
                self.previous_modif = others[current_modif_number - 1]
            if current_modif_number < len(others):
                self.next_modif = others[current_modif_number]

        comment_fld = CommentField(
            form_default='',
            db_default=None if default_modif is None
                else default_modif.comment,
        )

        self.modif_type = modif_type
        self.made_on = made_on_fld.value
        self.modif_number = current_modif_number
        self.made_by = made_by_fld.value
        self.comment = comment_fld.value

        super().__init__(
            fields=[modif_type_fld, made_on_fld, made_after_fld, made_by_fld,
                    comment_fld],
            sub_forms=[],
        )

    def _is_coherent(self) -> tuple[bool, str]:
        """Refuse a date outside the neighbouring modifications' dates.

        The date must be between those of `previous_modif` and
        `next_modif` (equal dates are accepted, since two modifications
        can be made the same day). See `Form._is_coherent`.
        """
        if self.made_on is None:
            return True, ''
        if self.previous_modif and self.previous_modif.made_on > self.made_on:
            return False, (f"The date of this modification cannot be "
                           f"before that of the previous modification "
                           f"({self.previous_modif.made_on}).")
        if self.next_modif and self.next_modif.made_on < self.made_on:
            return False, (f"The date of this modification cannot be "
                           f"after that of the next modification "
                           f"({self.next_modif.made_on}).")
        return True, ''

    def to_film_modif(self, film: Film, id_: int|None = None):
        """Build the unsaved `FilmModification` row.

        Doesn't check validity: `RootForm` calls it right away, so
        columns can be None while the form is incomplete.

        Args:
            film: The modified film.
            id_: Id of the modification being edited, so that saving
                updates its row; None for a new modification.

        Returns:
            The modification, without its subtype rows.
        """
        modif = FilmModification(
            id=id_,
            made_on=self.made_on,
            modif_number=self.modif_number,
            made_by_email=self.made_by,
            comment=self.comment,
            modif_type=self.modif_type,
            film=film,
        )
        return modif


class RootForm(Form):
    """The whole film modification form.

    Attributes:
        film_modif: The unsaved `FilmModification` with its subtype
            rows attached (`annealings`, or `etchings` and below), ready
            for `save_with_dependent()`.
    """

    def __init__(self, default_film_modif: FilmModification|None, film: Film):
        """Draw the common fields, then the form of the chosen type.

        For an annealing, also plots the temperature profile.

        Args:
            default_film_modif: Existing modification to prefill from
                (edit pages), or None.
            film: The modified film.

        Raises:
            PausePageRun: While no type is chosen, and (from the
                sub-forms' `to_...` methods) while the chosen type's
                form is not valid. The page's "Submit" button is
                therefore only drawn once everything is valid.
        """
        st.header(film.label)
        if default_film_modif:
            st.header("Edit Film Modification")
        else:
            st.header("Film Modification")
        base_info_form = ModifBaseInfoForm(default_film_modif, film)
        film_modif = base_info_form.to_film_modif(
            film, id_=default_film_modif.id if default_film_modif else None)

        annealing_form, ion_etching_form = None, None

        if not film_modif.modif_type:
            raise PausePageRun

        st.divider()

        # Each case builds the subtype rows and attaches them to
        # `film_modif` as lists of length 1 (see "Subtypes" in
        # CLAUDE.md).
        match film_modif.modif_type:
            case FilmModifType.ANNEALING:
                if default_film_modif:
                    default_annealing = default_film_modif.annealings[0]
                else:
                    default_annealing = None
                annealing_form = AnnealingForm(default_annealing)
                annealing = annealing_form.to_annealing(film_modif)
                fig = AnnealingStep.get_figure(annealing.steps)
                st.plotly_chart(fig)
                film_modif.annealings = [annealing]

            case FilmModifType.ION_BEAM_ETCHING:
                if default_film_modif:
                    beam_etch = default_film_modif.etchings[0].ion_etchings[0]
                else:
                    beam_etch = None
                ion_etching_form = IonEtchingForm(beam_etch)
                etching = ion_etching_form.to_ion_etching(film_modif)
                film_modif.etchings = [etching]

            case FilmModifType.WET_ETCHING:
                if default_film_modif:
                    wet_etch = default_film_modif.etchings[0].wet_etchings[0]
                else:
                    wet_etch = None
                wet_etch_form = WetEtchingForm(wet_etch)
                etching = wet_etch_form.to_wet_etching(film_modif)
                film_modif.etchings = [etching]

            case FilmModifType.LIFT_OFF:
                if default_film_modif:
                    lift_off = default_film_modif.etchings[0].lift_offs[0]
                else:
                    lift_off = None
                lift_off_form = LiftOffForm(lift_off)
                etching = lift_off_form.to_lift_off_etching(film_modif)
                film_modif.etchings = [etching]

        self.film_modif = film_modif

        # The wet etching and lift-off forms are not listed here; their
        # validity is still enforced by the `PausePageRun` raised in
        # their `to_...` methods.
        super().__init__(
            fields=[],
            sub_forms=[base_info_form, annealing_form, ion_etching_form],
        )

    def _is_coherent(self) -> tuple[bool, str]:
        """No cross-field rule. See `Form._is_coherent`."""
        return True, ''
