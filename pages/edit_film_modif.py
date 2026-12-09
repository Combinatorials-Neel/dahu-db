"""Page for editing a film modification (annealing or etching).

The modification is chosen by the `film_modif_id` query parameter (a
`name=value` pair after the `?` of the URL, see `IdType.FILM_MODIF`). The
form is `new_film_modif.sub_forms.RootForm`, prefilled from the existing
modification. The film and the type cannot be changed; the date (which
must be between those of the neighbouring modifications), author,
position in the film's history, comment and process details can.

On submit, in one transaction (a group of DB writes that either all
succeed or are all cancelled), the old subtype rows (annealing steps, or
etching details) are deleted, then the `FilmModification` row is updated
in place, keeping its id, the new subtype rows are inserted and the
other modifications of the film are renumbered if the position changed.
The row itself is not deleted and re-inserted because the
characterizations made after this modification point to it
(`on_delete='RESTRICT'`), and because deleting it would renumber the
following modifications. The user is then sent to the film's library
page.
"""
import streamlit as st

from pages.components.forms.base_classes import PausePageRun
from pages.components.forms.new_film_modif.sub_forms import RootForm
from pages.components.general import init_page, \
    switch_to_submit_successful, current_params
from logic.constants import IdType, SessionKeys as Sk
from logic.lab_modelization.base_classes import db
from logic.lab_modelization.db_models import FilmModification
from logic.page_list import pages

init_page(pages.edit_film_modif)

st.set_page_config(layout="centered")

modif_id = current_params()[IdType.FILM_MODIF]
old_modif: FilmModification = FilmModification.get_by_id(modif_id)
film = old_modif.film
# Read by the "previous film modification" field (see `get_options` in
# `new_film_modif/fields.py`); `init_page` cleared it on arrival.
st.session_state[Sk.CURRENT_FILM] = film

try:
    # Raises `PausePageRun` until the whole form is valid, so the
    # button below only appears then.
    root_form = RootForm(old_modif, film)
    new_modif = root_form.film_modif

    if st.button("Submit", disabled=not root_form.is_valid, type="primary"):
        with db.atomic():
            old_modif.delete_parts()
            # `new_modif` has the old id: its row is updated, and the
            # new parts (which have no id) are inserted.
            new_modif.save_with_dependent()
            # The other modifications follow in the order they had, with
            # a gap left at the new position, closed here.
            others = [m for m in film.ordered_modifs()
                      if m.id != old_modif.id]
            for i, other in enumerate(others):
                number = i if i < new_modif.modif_number else i + 1
                if other.modif_number != number:
                    other.modif_number = number
                    other.save(shift_subsequent_modifs=False)

        switch_to_submit_successful(
            redirect_to=pages.inspect_lib,
            id_type=IdType.LIB,
            object_id=film.library.id,
        )

except PausePageRun:
    pass
