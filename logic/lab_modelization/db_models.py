"""All the Peewee models (DB tables) of Dahu DB.

A Peewee "model" is an ORM class (Object Relational Mapping: a class
whose instances are rows of a DB table, and whose class attributes are
its columns). Every model subclasses `_BaseModel` from `base_classes`.

The models, grouped by topic:

- Substrates: `Substrate`, made of `SubstrateLayer`s.
- Targets: `Target`, with dated `DeteriorationState`s. Each state has a
  `TargetPhoto` and `Patch`es (pieces of material placed on the target),
  each patch being a polygon of `Vertex`es on the photo.
- Libraries and films: `Library` (exactly one `Film`), `LibraryFile`,
  `FilmLayer` with its subtype `MagnetronSputtering` or
  `TriodeSputtering`, and `TargetUse` (which targets made which layer).
- Film modifications: `FilmModification`, with subtype `Annealing`
  (made of `AnnealingStep`s) or `Etching`. An etching is in turn an
  `IonBeamEtching` (with `PlasmaConstituent`s), a `WetEtching` (with
  `EtchingSolvent`s) or a `LiftOffEtching`. `Pattern` and `Recipe` are
  uploaded files used by etchings.
- Characterizations: `Charac` (with its data file, a `CharacFile`), its
  EDX subtype `Edx` (with one `ChemicalElementEdx` per element), and
  `CharacReference` (lets a library point to a charac made on another
  film).
- Calibration files: `MokeCoilFactor`, `EsrfPoni`.
- Compositions: `StoichioElement`, one element of a chemical formula,
  owned by a substrate layer, patch, film layer, annealing step or
  plasma constituent.
- Uploaded files: `UserUploadedFile` and its subclasses keep metadata in
  the DB and the bytes in `user_data/`.
- App bookkeeping: `AppMetadata` (single row: backup and problem-check
  schedule, app version) and `AppLog` (event log).

A "subtype" is a separate table with a unique foreign key to the general
row; an enum column on the general row says which subtype applies.

`dahu_db_models`, at the bottom, collects every model of this module; it
is used by table creation, the integrity checks and the XLSX export. So
new models must be defined in this file.

Physical quantities are stored in SI base units (see `logic.units`).
"""
import inspect
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from random import Random
from time import sleep
from typing import Self, Iterable, Any, cast, BinaryIO, Callable

import chemparse
import h5py
import numpy as np
import plotly.graph_objects as go
import streamlit as st
from pandas import DataFrame
from peewee import (
    CharField, DateTimeField, ForeignKeyField, FloatField, IntegerField,
    BooleanField, DateField, TextField, Check, DoesNotExist)
from pint.registry import Quantity
from plotly import express as px
from plotly.graph_objs import Scatter, Figure
from pyparsing import alphanums

from pages.components.heatmaps import make_heatmaps_from_hdf5
from dahu_db_config import DOMAIN, PROBLEM_CHECK_INTERVAL, APP_VERSION
from logic.constants import (ROOM_TEMPERATURE_CELSIUS, IdType,
                             USER_DATA_PATH, CookieKeys as Ck)
from logic.lab_modelization.base_classes import _BaseModel, \
    DependentBackref, Event
from logic.lab_modelization.db_enums import (
    SputteringSystem, FilmLayerFunction,
    MagnetronSputteringGenerator as MSGenerator,
    FilmModifType, Furnace, MagnetronMachineModel as MMModel,
    PixelCoordinateSystem,
    ChemicalElement, LogSeverity, EventType, IbeMachine, CharacType, XLine,
)
from logic.lab_modelization.other_classes import MixtureConstituent
from logic.math_tools import VertexList
from logic.page_list import pages
from logic.units import ur, db_units, db_units_explanation, to_db_magnitude, \
    astropy_to_pint, from_db_unit


# FIELD TYPES:
# https://docs.peewee-orm.com/en/latest/peewee/models.html#fields

# The 'foreign_keys': 1 is required to enforce foreign key constraints.

class Substrate(_BaseModel):
    """A substrate type on which films are deposited (one DB row).

    Each class in this module is a Peewee "model": an ORM class (Object
    Relational Mapping, a class whose instances are rows of a DB table).

    A substrate is a stack of `SubstrateLayer`s (its "parts"). Several
    films can share the same substrate type, through `Film.substrate`.

    Attributes:
        label: Unique human-readable name. Not NULL.
        comment: Free text. Can be NULL.
        layers: Backref to the `SubstrateLayer`s of this substrate. A
            backref is the reverse side of a foreign key (a column
            holding the id of a row in another table): here, every
            layer row whose `substrate` column points to this row.
        log_db_write: True, so every save and delete writes an
            `AppLog` row (needs a live Streamlit session).
    """
    label = CharField(unique=True)
    comment = CharField(null=True)

    layers: DependentBackref[SubstrateLayer]
    # layers: DependentBackref[SubstrateLayer]

    log_db_write = True

    def __init__(self, *args, label: str | None = None,
                 comment: str | None = None, **kwargs):
        """Create an unsaved substrate.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            label: See the class docstring.
            comment: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete all the layers of this substrate, recursively.

        See `_BaseModel.delete_parts`.
        """
        for l in self.layers:
            l.delete_with_parts()

    @classmethod
    def already_taken_names(cls):
        """List the labels of all substrates in the DB.

        Used by forms to refuse a label that already exists.

        Returns:
            The labels, sorted alphabetically.
        """
        names = sorted({s.label for s in Substrate.select()},
                       key=lambda label: label)
        return names

    def libraries(self) -> set[Library]:
        """Find the libraries whose film was deposited on this substrate.

        Returns:
            The libraries (empty set if none).
        """
        libraries = (Library
                     .select()
                     .join(Film, on=(Film.library == Library.id))
                     .where(Film.substrate == self))
        return set(libraries)

    def can_be_deleted(self):
        """Tell whether no library uses this substrate.

        Returns:
            True if no film was deposited on this substrate.
        """
        return len(self.libraries()) == 0

    def url(self):
        """Build the absolute URL of this substrate's inspection page.

        Returns:
            The URL, with the substrate id as a query parameter (a
            `name=value` pair after the `?` of a URL).
        """
        page_name = pages.inspect_substrate.url_path
        # noinspection HttpUrlsUsage
        return f"http://{DOMAIN}/{page_name}?{IdType.SUB}={self.id}"

    @classmethod
    def from_label(cls, label: str) -> Substrate:
        """Load the substrate with the given label from the DB.

        Args:
            label: Label of the substrate.

        Returns:
            The substrate.

        Raises:
            DoesNotExist: No substrate has this label (raised by Peewee).
        """
        return Substrate.get(Substrate.label == label)

    @property
    def ordered_layers(self) -> list[SubstrateLayer]:
        layers = [l for l in self.layers]
        def position(layer: SubstrateLayer):
            return layer.position_from_back
        return sorted(layers, key=position)


class SubstrateLayer(_BaseModel):
    """One layer of a `Substrate`, with its composition and orientation.

    Attributes:
        thickness: Layer thickness, in m (UI unit: µm, see
            `ThicknessField`). Can be NULL.
        h: First Miller index of the crystal orientation. NULL when the
            layer has no given orientation (then `k` and `l` are NULL
            too).
        k: Second Miller index. Can be NULL.
        l: Third Miller index. Can be NULL.
        position_from_back: Index of the layer in the stack, starting at
            0 for the layer at the back of the substrate. Not NULL.
        substrate: Foreign key to the substrate this layer belongs to.
            `RESTRICT` means the DB refuses to delete a substrate that
            still has layers. Not NULL.
        stoichio: Backref to the `StoichioElement`s giving the layer's
            chemical composition.
    """
    thickness = FloatField(null=True)
    h: IntegerField|None = IntegerField(null=True)
    k: IntegerField|None = IntegerField(null=True)
    l: IntegerField|None = IntegerField(null=True)
    position_from_back: int = cast(Any, IntegerField())
    # We use cast to tell the IDE that the output of the ForeignKeyField is a
    # Model.
    substrate: Substrate = cast(Any, ForeignKeyField(
        Substrate, on_delete='RESTRICT', backref='layers'))

    stoichio: DependentBackref[StoichioElement]

    def __init__(self, *args,
                 thickness: float | None = None,
                 h: int | None = None,
                 k: int | None = None,
                 l: int | None = None,
                 substrate: Substrate | None = None,
                 position_from_back: int | None = None,
                 **kwargs):
        """Create an unsaved substrate layer.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            thickness: See the class docstring.
            h: See the class docstring.
            k: See the class docstring.
            l: See the class docstring.
            substrate: See the class docstring.
            position_from_back: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the composition elements of this layer.

        See `_BaseModel.delete_parts`.
        """
        for s in self.stoichio:
            s.delete_with_parts()

    @classmethod
    def from_stoichio(cls, stoichio: str, thickness: float | None,
                      h: int | None, k: int | None,
                      l: int | None, substrate: Substrate | None,
                      position_from_back: int | None):
        """Create an unsaved layer together with its composition.

        Called by the new-substrate form when it builds the object
        graph. Nothing is saved: use `save_with_dependent()`.

        Args:
            stoichio: Chemical formula, parsed by
                `StoichioElement.from_str`.
            thickness: Thickness, in m.
            h: See the class docstring.
            k: See the class docstring.
            l: See the class docstring.
            substrate: See the class docstring.
            position_from_back: See the class docstring.

        Returns:
            The layer, with its `stoichio` list filled.
        """
        # `stoichio` is not a column, so `get_model_kwargs` drops it.
        init_kwargs = cls.get_model_kwargs(locals())
        layer = SubstrateLayer(**init_kwargs)
        layer.stoichio = StoichioElement.from_str(
            stoichio, StoichioElement.substrate_layer, layer
        )
        return layer

    def crystal_struct_str(self) -> str | None:
        """Format the Miller indices for display, e.g. `(1 0 0)`.

        Returns:
            The formatted indices, or None if the layer has no
            orientation.
        """
        if self.h is None:
            return None
        else:
            return f'({self.h} {self.k} {self.l})'


class Target(_BaseModel):
    """A sputtering target, followed through its dated states.

    Attributes:
        made_on: Date the target was made. Not NULL.
        made_by_email: Email address of the person who made it. Not
            NULL.
        label: Unique human-readable name. Not NULL.
        previous_version: Foreign key to the target this one is a new
            version of (a "self-referencing" foreign key: it points to
            the same table). NULL if it is not a new version. Set to
            NULL if the previous version is deleted.
        is_archived: True when the target is archived. Archived targets
            are hidden in the browse page by default. Not NULL.
        states: Backref to the target's `DeteriorationState`s, one per
            date. Its parts.
        uses: Backref to the `TargetUse`s linking this target to the
            film layers deposited with it.
        next_versions: Backref to the targets whose `previous_version`
            is this one.
        log_db_write: True, so every save and delete writes an
            `AppLog` row (needs a live Streamlit session).
    """
    made_on = DateField()
    made_by_email = CharField()
    label = CharField(unique=True)
    previous_version: Target | None = cast(Any, ForeignKeyField(
        'self', null=True, on_delete='SET NULL', backref='next_versions'))
    is_archived = BooleanField()

    states: DependentBackref[DeteriorationState]
    uses: DependentBackref[TargetUse]
    next_versions: DependentBackref[Target]

    log_db_write = True

    def __init__(self, *args, made_on: datetime | None = None,
                 made_by_email: str | None = None,
                 is_archived: bool | None = None,
                 label: str | None = None,
                 previous_version: Target | None = None,
                 **kwargs):
        """Create an unsaved target.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            made_on: See the class docstring.
            made_by_email: See the class docstring.
            is_archived: See the class docstring.
            label: See the class docstring.
            previous_version: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the target's states, recursively.

        `uses` are not deleted: a target still used by a film layer
        can't be deleted (see `can_be_deleted`).

        See `_BaseModel.delete_parts`.
        """
        for s in self.states:
            s.delete_with_parts()

    @classmethod
    def already_taken_names(cls):
        """List the labels of all targets in the DB.

        Used by forms to refuse a label that already exists.

        Returns:
            The labels, sorted alphabetically.
        """
        names = sorted({t.label for t in Target.select()},
                       key=lambda name: name)
        return names

    @property
    def last_state(self) -> DeteriorationState:
        """The most recent state of the target (one DB query).

        Raises:
            IndexError: The target has no state.
        """
        return self.old_to_recent_states()[-1]

    def old_to_recent_states(self) -> list[DeteriorationState]:
        """Load the target's states from the DB, oldest first.

        Returns:
            The states, sorted by date.
        """
        return list(DeteriorationState.select()
                    .where(DeteriorationState.target == self)
                    .order_by(DeteriorationState.date.asc()))

    @classmethod
    def from_label(cls, label: str) -> Target:
        """Load the target with the given label from the DB.

        Args:
            label: Label of the target.

        Returns:
            The target.

        Raises:
            DoesNotExist: No target has this label (raised by Peewee).
        """
        return Target.get(Target.label == label)

    def libraries(self) -> set[Library]:
        """Find the libraries made with any state of this target.

        Returns:
            The union of the libraries of every state.

        Raises:
            TypeError: The target has no state (`set.union` then gets
                no argument).
        """
        return set.union(*(state.libraries() for state in self.states))
        # TODO Add `if state` in case state is None.

    def url(self):
        """Build the absolute URL of this target's inspection page.

        Returns:
            The URL, with the target id as a query parameter.
        """
        page_name = pages.inspect_target.url_path
        # noinspection HttpUrlsUsage
        return f"http://{DOMAIN}/{page_name}?{IdType.TARGET}={self.id}"

    def can_be_deleted(self):
        """Tell whether no film layer was deposited with this target.

        Returns:
            True if the target has no `TargetUse`.
        """
        return len(self.uses) == 0

    def comments(self) -> list[tuple[datetime, str]]:
        """Collect the non-empty comments of the target's states.

        Returns:
            `(state date, comment)` pairs, in the order of `states`
            (not sorted by date).
        """
        return [(state.date, state.comment)  # noqa Wrong warning.
                for state in self.states
                if state.comment]


class MokeCoilFactor(_BaseModel):
    """A calibration factor of the MOKE coil, valid over a date range.

    MOKE is the magneto-optic Kerr effect setup. This model is not used
    anywhere else in the code yet.

    Attributes:
        validity_start: First date the factor applies. Not NULL.
        validity_end: Last date the factor applies. Not NULL.
        factor: The calibration factor (unit not given in the code).
            Not NULL.
        comment: Free text. Can be NULL.
        log_db_write: True, so every save and delete writes an
            `AppLog` row (needs a live Streamlit session).
    """
    validity_start = DateField()
    validity_end = DateField()
    factor = FloatField()
    comment = CharField(null=True)

    log_db_write = True

    def __init__(self, *args, validity_start: datetime | None = None,
                 validity_end: datetime | None = None,
                 factor: float | None = None, comment: str | None = None,
                 **kwargs):
        """Create an unsaved coil factor.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            validity_start: See the class docstring.
            validity_end: See the class docstring.
            factor: See the class docstring.
            comment: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass


class EsrfPoni(_BaseModel):
    """ESRF detector geometry (a pyFAI "PONI" file), valid over dates.

    PONI ("point of normal incidence") files describe where an X-ray
    detector sits relative to the sample, for diffraction measurements
    at the ESRF synchrotron. The columns are the parameters of a PONI
    file. This model is not used anywhere else in the code yet, and the
    code does not say in which units the values are stored.

    Attributes:
        validity_start: First date the geometry applies. Not NULL.
        validity_end: Last date the geometry applies. Not NULL.
        distance: Sample-to-detector distance. Not NULL.
        poni1: First coordinate of the PONI on the detector. Not NULL.
        poni2: Second coordinate of the PONI on the detector. Not NULL.
        rot1: First detector rotation. Not NULL.
        rot2: Second detector rotation. Not NULL.
        rot3: Third detector rotation. Not NULL.
        wavelength: X-ray wavelength. Not NULL.
        comment: Free text. Can be NULL.
        log_db_write: True, so every save and delete writes an
            `AppLog` row (needs a live Streamlit session).
    """
    validity_start = DateField()
    validity_end = DateField()
    distance = FloatField()
    poni1 = FloatField()
    poni2 = FloatField()
    rot1 = FloatField()
    rot2 = FloatField()
    rot3 = FloatField()
    wavelength = FloatField()
    comment = CharField(null=True)

    log_db_write = True

    def __init__(self, *args, validity_start: datetime | None = None,
                 validity_end: datetime | None = None,
                 distance: float | None = None, poni1: float | None = None,
                 poni2: float | None = None, rot1: float | None = None,
                 rot2: float | None = None,
                 rot3: float | None = None,
                 wavelength: float | None = None, comment: str | None = None,
                 **kwargs):
        """Create an unsaved PONI geometry.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            validity_start: See the class docstring.
            validity_end: See the class docstring.
            distance: See the class docstring.
            poni1: See the class docstring.
            poni2: See the class docstring.
            rot1: See the class docstring.
            rot2: See the class docstring.
            rot3: See the class docstring.
            wavelength: See the class docstring.
            comment: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass


class Library(_BaseModel):
    """A library: the measurements made on one film.

    It also covers measurements made on other films that would give the
    same results on this one, through `refs`.

    Attributes:
        label: Unique human-readable name. Not NULL.
        last_inspected_at: Date and time the library's page was last
            opened (updated at most every 5 minutes by the inspect
            page). Used to sort the browse page. Not NULL.
        comment: Free text. Can be NULL.
        is_archived: True when the library is archived. Not NULL.
        films: Backref to the library's film. Always a list of exactly
            one `Film`.
        general_files: Backref to the files uploaded for the library.
        refs: Backref to the `CharacReference`s pointing to
            characterizations made on other films.
        log_db_write: True, so every save and delete writes an
            `AppLog` row (needs a live Streamlit session).
    """
    label = CharField(unique=True)
    last_inspected_at = DateTimeField()
    comment = CharField(null=True)
    is_archived = BooleanField()

    films: DependentBackref[Film]  # Should be a list of exactly 1 element.
    general_files: DependentBackref[LibraryFile]
    refs: DependentBackref[CharacReference]

    log_db_write = True

    def __init__(self, *args, label: str | None = None,
                 last_inspected_at: datetime | None = None,
                 comment: str | None = None, is_archived: bool | None = None,
                 **kwargs):
        """Create an unsaved library.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            label: See the class docstring.
            last_inspected_at: See the class docstring.
            comment: See the class docstring.
            is_archived: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the film, uploaded files and references, recursively.

        See `_BaseModel.delete_parts`.
        """
        for f in self.films:
            f.delete_with_parts()
        for gf in self.general_files:
            gf.delete_with_parts()
        for r in self.refs:
            r.delete_with_parts()

    def ordered_characs(self) -> list[Charac]:
        """Load the characterizations made on this library's own film.

        Returns:
            The characterizations of the film, oldest first.
        """
        film = list(self.films)[0]
        characs = (Charac.select()
                   .where(Charac.film == film)
                   .order_by(Charac.made_on, Charac.id))
        return list(characs)

    def ordered_charac_refs(self) -> list[Charac]:
        """List the characterizations referenced from other films.

        Returns:
            The referenced characterizations, oldest first.
        """
        characs = [ref.charac for ref in self.refs]
        return sorted(characs, key=lambda charac: (charac.made_on, charac.id))

    def all_characs(self) -> list[Charac]:
        """List own and referenced characterizations together.

        Returns:
            Both lists merged, oldest first.
        """
        characs = self.ordered_characs() + self.ordered_charac_refs()
        return sorted(characs, key=lambda charac: (charac.made_on, charac.id))

    @classmethod
    def already_taken_names(cls):
        """List the labels of all libraries in the DB.

        Used by forms to refuse a label that already exists.

        Returns:
            The labels, sorted alphabetically.
        """
        names = sorted({l.label for l in Library.select()},
                       key=lambda label: label)
        return names

    @property
    def url(self):
        """Absolute URL of this library's inspection page.

        The library id is passed as a query parameter (a `name=value`
        pair after the `?` of a URL). Unlike `Substrate.url` and
        `Target.url`, this is a property, not a method.
        """
        page_name = pages.inspect_lib.url_path
        # noinspection HttpUrlsUsage
        return f"http://{DOMAIN}/{page_name}?{IdType.LIB}={self.id}"

    def dependent_libraries(self) -> list[Library]:
        """List the libraries that reference a charac made on this one.

        Those libraries lose a measurement if this library is deleted.

        Returns:
            The libraries (without duplicates), sorted by label.
        """
        film = list(self.films)[0]
        libs: dict[int, Library] = {}
        for charac in film.characs:
            for ref in charac.refs:
                libs[ref.lib.id] = ref.lib
        return sorted(libs.values(), key=lambda lib: lib.label)

    def can_be_deleted(self):
        """Tell whether no other library depends on this one.

        Returns:
            True if no other library references a characterization
            of this library's film (see `dependent_libraries`).
        """
        return len(self.dependent_libraries()) == 0


class Film(_BaseModel):
    """A deposited film: a stack of layers on a substrate.

    Each film belongs to exactly one `Library`. It is the film that
    gets modified (annealing, etching) and characterized.

    Attributes:
        label: Unique human-readable name. Not NULL.
        made_on: Deposition date. Not NULL.
        made_by_email: Email address of the person who made it. Not
            NULL.
        substrate: Foreign key to the substrate type used. "Deferred"
            means SQLite checks that the substrate exists only when the
            transaction (a group of DB writes applied all at once, or
            not at all) is committed, not at each write. Not NULL.
        library: Foreign key to the library this film belongs to.
            `RESTRICT` means the DB refuses to delete a library that
            still has a film. Not NULL.
        layers: Backref to the film's `FilmLayer`s. Its parts.
        modifs: Backref to the film's `FilmModification`s. Its parts.
        characs: Backref to the `Charac`s made on this film (not the
            ones other films made that this film's library merely
            references). Its parts.
    """
    label = CharField(unique=True)
    made_on = DateField()
    made_by_email = CharField()
    substrate: Substrate = cast(Any, ForeignKeyField(
        Substrate, deferrable='INITIALLY DEFERRED'))
    library: Library = cast(Any, ForeignKeyField(
        Library, on_delete='RESTRICT', backref='films'))

    layers: DependentBackref[FilmLayer]
    modifs: DependentBackref[FilmModification]
    characs: DependentBackref[Charac]

    def __init__(self, *args, label: str | None = None,
                 made_on: datetime | None = None,
                 made_by_email: str | None = None,
                 substrate: Substrate | None = None,
                 library: Library | None = None,
                 **kwargs):
        """Create an unsaved film.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            label: See the class docstring.
            made_on: See the class docstring.
            made_by_email: See the class docstring.
            substrate: See the class docstring.
            library: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the film's characs, layers and modifications.

        The characterizations go first: they point to the film and to
        its modifications (`on_delete='RESTRICT'`). Deleting a charac
        also deletes its data file (stored file included) and the
        references other libraries hold to it. See
        `_BaseModel.delete_parts`.
        """
        for c in self.characs:
            c.delete_with_parts()
        for l in self.layers:
            l.delete_with_parts()
        for m in self.modifs:
            m.delete_with_parts()

    @classmethod
    def already_taken_names(cls):
        """List the labels of all films in the DB.

        Used by forms to refuse a label that already exists.

        Returns:
            The labels, sorted alphabetically.
        """
        names = sorted({f.label for f in Film.select()},
                       key=lambda label: label)
        return names

    def ordered_modifs(self) -> list[FilmModification]:
        """Load the film's modifications from the DB, in order.

        Returns:
            The modifications, sorted by `modif_number`.
        """
        modifs = FilmModification.select().where(
            FilmModification.film == self)

        def get_modif_count(fm: FilmModification):
            """Sort key: the modification's number.

            Args:
                fm: The modification.

            Returns:
                Its `modif_number`.
            """
            return int(fm.modif_number)  # noqa

        return sorted(list(modifs), key=get_modif_count)

    @property
    def ordered_layers(self) -> list[FilmLayer]:
        """The film's layers, from the buffer side upwards.

        Sorted by `FilmLayer.position_from_buffer`.
        """
        layers = [l for l in self.layers]

        def position(layer: FilmLayer):
            """Sort key: the layer's position from the buffer.

            Args:
                layer: The layer.

            Returns:
                Its `position_from_buffer`.
            """
            return int(layer.position_from_buffer)

        return sorted(layers, key=position)

    @property
    def target_labels(self) -> list[str]:
        """Labels of the targets used for any layer, without duplicates.

        In no particular order.
        """
        labels: set[str] = set()
        for l in self.layers:
            for use in l.target_uses:
                labels.add(use.target.label)
        return list(labels)

    @property
    def targets(self) -> list[Target]:
        """Targets used for any layer, without duplicates.

        In no particular order. Makes one DB query per target.
        """
        targets: set[Target] = set()
        for l in self.target_labels:
            target = Target.from_label(l)
            targets.add(target)
        return list(targets)

    def films_with_same_targets(self) -> list[Film]:
        """Find the other films made with exactly the same targets.

        "Same targets" means the set of targets used over all layers
        is equal (which layer used which target, and how many times, is
        ignored). Used to propose which film a characterization could
        be borrowed from (see `CharacReference`).

        Returns:
            The other films (not this one), sorted by label. Empty if
            this film has no target use.
        """
        # One query for all films: (film id, target id) pairs.
        pairs = (TargetUse
                 .select(FilmLayer.film, TargetUse.target)
                 .join(FilmLayer)
                 .tuples())
        targets_by_film: dict[int, set[int]] = {}
        for film_id, target_id in pairs:
            targets_by_film.setdefault(film_id, set()).add(target_id)

        own_targets = targets_by_film.get(self.id, set())
        if not own_targets:
            return []
        same_ids = [film_id for film_id, target_ids
                    in targets_by_film.items()
                    if target_ids == own_targets and film_id != self.id]
        films = Film.select().where(Film.id.in_(same_ids))
        return sorted(films, key=lambda film: film.label)


class FilmLayer(_BaseModel):
    """One deposited layer of a `Film`.

    How the layer was sputtered is stored in a subtype: a separate
    table whose row points back to this one. `sputtering_system` says
    which one applies, `MagnetronSputtering` or `TriodeSputtering`.

    Attributes:
        position_from_buffer: Index of the layer in the film, starting
            at 0. Not NULL.
        deposit_temp: Deposition temperature, in K (UI unit: °C, see
            `DepositTempField`). Can be NULL.
        nominal_thickness: Intended thickness, in m (UI unit: nm, see
            `NominalThicknessField`). Can be NULL.
        shadow_mask_description: Free text on the shadow mask used. Can
            be NULL.
        function: Role of the layer, a `FilmLayerFunction` value. Not
            NULL.
        sputtering_system: Which sputtering subtype applies, a
            `SputteringSystem` value. Can be NULL.
        film: Foreign key to the film. `RESTRICT` means the DB refuses
            to delete a film that still has layers. Not NULL.
        nominal_stoichio: Backref to the `StoichioElement`s giving the
            intended composition.
        target_uses: Backref to the `TargetUse`s: the targets used to
            deposit this layer.
        magnetron_sputterings: Backref to the magnetron subtype. A list
            of 1 if the layer was magnetron-sputtered, else empty.
        triode_sputterings: Backref to the triode subtype. A list of 1
            if the layer was triode-sputtered, else empty.
    """
    position_from_buffer: IntegerField = IntegerField()
    deposit_temp = FloatField(null=True)
    nominal_thickness = FloatField(null=True)
    shadow_mask_description = CharField(null=True)
    function: FilmLayerFunction = cast(Any, CharField())
    sputtering_system: SputteringSystem | None = cast(Any, CharField(null=True))

    film: Film = cast(Any, ForeignKeyField(Film, on_delete='RESTRICT',
                                                  backref='layers'))

    nominal_stoichio: DependentBackref[StoichioElement]
    target_uses: DependentBackref[TargetUse]
    magnetron_sputterings: DependentBackref[MagnetronSputtering]  # List of 1.
    triode_sputterings: DependentBackref[TriodeSputtering]  # List of 1.

    def __init__(self, *args,
                 position_from_buffer: int | None = None,
                 deposit_temp: float | None = None,
                 nominal_thickness: float | None = None,
                 shadow_mask_description: str | None = None,
                 function: FilmLayerFunction | None = None,
                 sputtering_system: SputteringSystem | None = None,
                 film: Film | None = None,
                 **kwargs):
        """Create an unsaved film layer.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            position_from_buffer: See the class docstring.
            deposit_temp: See the class docstring.
            nominal_thickness: See the class docstring.
            shadow_mask_description: See the class docstring.
            function: See the class docstring.
            sputtering_system: See the class docstring.
            film: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete composition, target uses and sputtering subtype.

        See `_BaseModel.delete_parts`.
        """
        for ns in self.nominal_stoichio:
            ns.delete_with_parts()
        for tu in self.target_uses:
            tu.delete_with_parts()
        for ms in self.magnetron_sputterings:
            ms.delete_with_parts()
        for ts in self.triode_sputterings:
            ts.delete_with_parts()

    @property
    def element_str(self) -> str:
        """The nominal composition string with its digits removed."""
        from logic.utils import remove_digits
        return remove_digits(self.nominal_stoichio_str)

    @property
    def nominal_stoichio_str(self) -> str:
        """The nominal composition as a formula string.

        Raises:
            AssertionError: The layer has no composition.
        """
        str_ = StoichioElement.to_str(self.nominal_stoichio)
        assert len(str_) > 0
        return str_

    @property
    def sputtering(self) -> MagnetronSputtering | TriodeSputtering:
        """The layer's sputtering subtype row.

        If the layer doesn't have exactly one subtype, a CRITICAL
        `AppLog` row is written (needs a live Streamlit session), then
        the magnetron one is returned if there is one, else the triode
        one.

        Raises:
            IndexError: The layer has no subtype at all.
        """
        mag_sputters = self.magnetron_sputterings
        triode_sputters = self.triode_sputterings
        # TODO enters this if branch event with no sputtering. Fix this:
        if len(mag_sputters) + len(triode_sputters) != 1:
            event = Event(
                EventType.MULTIPLICITY_ERROR,
                notify=True,
                severity=LogSeverity.CRITICAL,
                description=f"A single film layer has two sputtering systems, "
                            f"which makes no sense. Concerned layer: \n{self}."
            )
            AppLog.save_new(event)
        if len(mag_sputters) == 1:
            return mag_sputters[0]
        else:
            return triode_sputters[0]

    @property
    def target_labels(self) -> list[str]:
        """Labels of the targets used to deposit this layer."""
        return [u.target.label for u in self.target_uses]

    @property
    def title_db_value_input_fields(self) \
            -> list[tuple[str, float | str, type[Any]]]:
        """`(title, DB value, field class)` for each displayed column.

        The field class converts the DB value to UI units for display
        (see `data_string()`). Imported here, not at the top of the
        module, to avoid a circular import.
        """
        from pages.components.forms.new_library.fields import (
            DepositTempField, ShadowMaskField,
            FilmLayerFunctionField, NominalStoichioField, NominalThicknessField,
        )
        return [  # noqa Type warning.
            ('Deposit temp.', self.deposit_temp, DepositTempField),
            ('Nominal thickness', self.nominal_thickness,
             NominalThicknessField),
            ('Shadow mask', self.shadow_mask_description, ShadowMaskField),
            ('Function', self.function, FilmLayerFunctionField),
            ('Nominal stoichio.', StoichioElement.to_str(self.nominal_stoichio),
             NominalStoichioField),
        ]


class MagnetronSputtering(_BaseModel):
    """Magnetron sputtering parameters of one `FilmLayer` (a subtype).

    Attributes:
        deposit_distance: Target-to-substrate distance, in m (UI unit:
            mm, see `DepositDistanceField`). Can be NULL.
        deposit_angle: Deposition angle, in rad (UI unit: degree, see
            `DepositAngleField`). Can be NULL.
        deposit_power: Generator power, in W. Can be NULL.
        deposit_duration: Deposition duration, in s. Can be NULL.
        generator: Generator used, an `MSGenerator` value. Can be NULL.
        machine_model: Sputtering machine, an `MMModel` value. Can be
            NULL.
        film_layer: Foreign key to the layer. Unique, so a layer has at
            most one magnetron row. Not NULL.
    """
    deposit_distance = FloatField(null=True)
    deposit_angle = FloatField(null=True)
    deposit_power = FloatField(null=True)
    deposit_duration = FloatField(null=True)
    generator: MSGenerator | None = cast(Any, CharField(null=True))
    machine_model: MMModel | None = cast(Any, CharField(null=True))

    film_layer: FilmLayer = cast(Any, ForeignKeyField(
        FilmLayer, on_delete='RESTRICT', backref='magnetron_sputterings',
        unique=True,
    ))

    def __init__(self, *args, deposit_distance: float | None = None,
                 deposit_angle: float | None = None,
                 deposit_power: float | None = None,
                 deposit_duration: float | None = None,
                 generator: MSGenerator | None = None,
                 machine_model: MMModel | None = None,
                 film_layer: FilmLayer | None = None
                 , **kwargs):
        """Create an unsaved magnetron sputtering row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            deposit_distance: See the class docstring.
            deposit_angle: See the class docstring.
            deposit_power: See the class docstring.
            deposit_duration: See the class docstring.
            generator: See the class docstring.
            machine_model: See the class docstring.
            film_layer: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass

    @property
    def title_db_value_input_fields(self):
        """`(title, DB value, field class)` for each displayed column.

        See `FilmLayer.title_db_value_input_fields`.
        """
        from pages.components.forms.new_library.fields import DepositDistanceField, \
            DepositAngleField, DepositPowerField, DepositDurationField, \
            MagnetronGeneratorField, MagnetronModelField
        return [
            ('Deposit distance', self.deposit_distance, DepositDistanceField),
            ('Deposit angle', self.deposit_angle, DepositAngleField),
            ('Power', self.deposit_power, DepositPowerField),
            ('Duration', self.deposit_duration, DepositDurationField),
            ('Generator', self.generator, MagnetronGeneratorField),
            ('Machine model', self.machine_model, MagnetronModelField),
        ]


class TriodeSputtering(_BaseModel):
    """Triode sputtering parameters of one `FilmLayer` (a subtype).

    UI units are those of the field class of the same name in
    `components.forms.new_library.fields`.

    Attributes:
        has_active_cooling: Whether the substrate was actively cooled.
            Can be NULL.
        rotation_speed: Substrate rotation speed, in rad/s (UI unit:
            rpm). Can be NULL.
        filament_current_start: Filament current at the start, in A.
            Can be NULL.
        filament_current_end: Filament current at the end, in A. Can be
            NULL.
        anode_current: Anode current, in A. Can be NULL.
        anode_voltage: Anode voltage, in V. Can be NULL.
        cathode_current: Cathode current, in A. Can be NULL.
        cathode_voltage: Cathode voltage, in V. Can be NULL.
        deposit_rate: Deposition rate, in m/s (UI unit: nm/s). Can be
            NULL.
        argon_flow: Argon flow, in m³/s (UI unit: m³/s too). Can be
            NULL.
        nitrogen_flow: Nitrogen flow, in m³/s (the form's label says
            SCCM, but its unit is m³/s). Can be NULL.
        pressure: Pressure, in Pa. Can be NULL.
        deposit_duration: Deposition duration, in s. Can be NULL.
        presputtering_thickness: Thickness removed by presputtering, in
            m (UI unit: nm). Can be NULL.
        film_layer: Foreign key to the layer. Unique, so a layer has at
            most one triode row. Not NULL.
    """
    has_active_cooling = BooleanField(null=True)
    rotation_speed = FloatField(null=True)
    filament_current_start = FloatField(null=True)
    filament_current_end = FloatField(null=True)
    anode_current = FloatField(null=True)
    anode_voltage = FloatField(null=True)
    cathode_current = FloatField(null=True)
    cathode_voltage = FloatField(null=True)
    deposit_rate = FloatField(null=True)
    argon_flow = FloatField(null=True)
    nitrogen_flow = FloatField(null=True)
    pressure = FloatField(null=True)
    deposit_duration = FloatField(null=True)
    presputtering_thickness = FloatField(null=True)

    film_layer: FilmLayer = cast(Any, ForeignKeyField(
        FilmLayer, on_delete='RESTRICT', backref='triode_sputterings',
        unique=True,
    ))

    def __init__(self, *args,
                 has_active_cooling: bool | None = None,
                 rotation_speed: float | None = None,
                 filament_current_start: float | None = None,
                 filament_current_end: float | None = None,
                 anode_current: float | None = None,
                 anode_voltage: float | None = None,
                 cathode_current: float | None = None,
                 cathode_voltage: float | None = None,
                 deposit_rate: float | None = None,
                 argon_flow: float | None = None,
                 nitrogen_flow: float | None = None,
                 pressure: float | None = None,
                 deposit_duration: float | None = None,
                 presputtering_thickness: float | None = None,
                 film_layer: FilmLayer | None = None,
                 **kwargs
                 ):
        """Create an unsaved triode sputtering row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            has_active_cooling: See the class docstring.
            rotation_speed: See the class docstring.
            filament_current_start: See the class docstring.
            filament_current_end: See the class docstring.
            anode_current: See the class docstring.
            anode_voltage: See the class docstring.
            cathode_current: See the class docstring.
            cathode_voltage: See the class docstring.
            deposit_rate: See the class docstring.
            argon_flow: See the class docstring.
            nitrogen_flow: See the class docstring.
            pressure: See the class docstring.
            deposit_duration: See the class docstring.
            presputtering_thickness: See the class docstring.
            film_layer: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass

    @property
    def deposit_power(self) -> float:
        """Always None: no power is recorded for triode sputtering.

        Exists so that `FilmLayer.sputtering.deposit_power` works for
        both subtypes (used by the inspect-library page).
        """
        return None  # noqa TODO Can we define a power for triode?

    @property
    def title_db_value_input_fields(self):
        """`(title, DB value, field class)` for each displayed column.

        See `FilmLayer.title_db_value_input_fields`.
        """
        from pages.components.forms.new_library.fields import (
            HasActiveCoolingField, RotationSpeedField,
            FilamentCurrentStartField, FilamentCurrentEndField,
            AnodeCurrentField, AnodeVoltageField, CathodeCurrentField,
            CathodeVoltageField, DepositRateField, ArgonFlowField,
            NitrogenFlowField, PressureField, DepositDurationField,
            PresputteringThicknessField
        )
        return [
            ('Has active cooling', self.has_active_cooling,
             HasActiveCoolingField),
            ('Rotation speed', self.rotation_speed, RotationSpeedField),
            ('Filament current start', self.filament_current_start,
             FilamentCurrentStartField),
            ('Filament current end', self.filament_current_end,
             FilamentCurrentEndField),
            ('Anode current', self.anode_current, AnodeCurrentField),
            ('Anode voltage', self.anode_voltage, AnodeVoltageField),
            ('Cathode current', self.cathode_current, CathodeCurrentField),
            ('Cathode voltage', self.cathode_voltage, CathodeVoltageField),
            ('Deposit rate', self.deposit_rate, DepositRateField),
            ('Argon flow', self.argon_flow, ArgonFlowField),
            ('Nitrogen flow', self.nitrogen_flow, NitrogenFlowField),
            ('Pressure', self.pressure, PressureField),
            ('Deposit duration', self.deposit_duration, DepositDurationField),
            ('Presputtering thickness', self.presputtering_thickness,
             PresputteringThicknessField),
        ]


class UserUploadedFile(_BaseModel):
    """Base model for a file uploaded by a user.

    The DB row holds the metadata; the file bytes live in
    `user_data/<internal_file_name>`. Subclasses (`Pattern`, `Recipe`,
    `LibraryFile`, `CharacFile`, `TargetPhoto`) each get their own table
    with copies of these columns (Peewee inheritance, no shared parent
    table).

    Attributes:
        label: Name chosen by the user, shown on download buttons. Not
            NULL. `Pattern` and `Recipe` pages require it to be unique
            (see `label_is_taken`), but the DB does not enforce it.
        internal_file_name: Name of the file in `user_data/` (see
            `new_internal_file_name`). Unique, not NULL.
        original_file_name: Name of the file on the user's computer
            when uploaded. Not NULL.
        upload_date: Day of the upload. Not NULL.
        _file_bytes: Cache of the file content, not stored in the DB.
            Set it before `save_bytes`, or let `file_bytes` read it
            from disk.
    """
    label: str = cast(Any, CharField())
    internal_file_name: str = cast(Any, CharField(unique=True))
    original_file_name: str = cast(Any, CharField())
    upload_date = DateField()

    _file_bytes: bytes | None = None  # Not in DB.

    def __init__(self, *args, label: str | None = None,
                 internal_file_name: str | None = None,
                 original_file_name: str | None = None,
                 upload_date: datetime | None = None,
                 **kwargs):
        """Create an unsaved uploaded-file row.

        Each keyword sets the column of the same name. The file bytes
        are not written: set `file_bytes`, then call `save_bytes`.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            label: See the class docstring.
            internal_file_name: See the class docstring.
            original_file_name: See the class docstring.
            upload_date: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    @property
    def download_file_name(self):
        """File name proposed to the browser when downloading.

        `<class name>_<label>_<original file name>`.
        """
        class_name = self.__class__.__name__
        return f'{class_name}_{self.label}_{self.original_file_name}'

    @classmethod
    def get_problems(cls) -> Iterable[Event]:
        """Yield the integrity problems of this table.

        Adds one "file missing" event for each row whose file is not in
        `user_data/`, then the checks of `_BaseModel.get_problems`.

        Returns:
            The problems found, as `Event`s (written to `AppLog` by
            `logic.db_integrity`).
        """
        # Finding files that don't exist any more:
        for file in cls.select():
            file: UserUploadedFile
            if not file.get_path().is_file():
                yield Event.from_file_missing(file)

        for prob in super().get_problems():
            yield prob

    @classmethod
    def new_internal_file_name(cls, label: str, original_file_name: str):
        """Build a new name for storing a file in `user_data/`.

        A random string makes the name unique, even if two uploads have
        the same label and original name.

        Args:
            label: The file's label.
            original_file_name: Name of the file on the user's computer.

        Returns:
            `<class name>_<label>_<random string>_<original file name>`.
        """
        from logic.utils import rand_str
        return f'{cls.__name__}_{label}_{rand_str()}_{original_file_name}'

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass

    def delete_related_files(self):
        """Delete the stored file from `user_data/`, if it exists.

        Called by `delete_with_parts` after the row is deleted. See
        `_BaseModel.delete_related_files`.
        """
        try:
            Path.unlink(self.get_path())
            # Reason for the 0.1 s pause unknown (see DOC_NOTES.md).
            sleep(.1)
        except FileNotFoundError:
            pass

    def get_path(self):
        """Path of the stored file.

        Returns:
            `user_data/<internal_file_name>`, relative to the repo root.
        """
        return USER_DATA_PATH.joinpath(self.internal_file_name)

    @property
    def file_bytes(self):
        """Content of the file, read from disk on first access.

        The result is cached in `_file_bytes`. None if the file is
        missing from `user_data/`.
        """
        if self._file_bytes is None:
            try:
                with open(self.get_path(), 'rb') as file:
                    self._file_bytes = file.read()
            except FileNotFoundError:
                self._file_bytes = None
        return self._file_bytes

    @file_bytes.setter
    def file_bytes(self, file_bytes: bytes):
        """Set the content to write later with `save_bytes`.

        Args:
            file_bytes: The new file content.
        """
        self._file_bytes = file_bytes

    def retrieve_file_bytes(self):
        """Read the file from disk into the `file_bytes` cache.

        Unlike `file_bytes`, always reads the disk.

        Raises:
            FileNotFoundError: If the file is missing.
        """
        with open(self.get_path(), 'rb') as file:
            bytes_ = file.read()
        self.file_bytes = bytes_

    def save_bytes(self):
        """Write `file_bytes` to `user_data/<internal_file_name>`.

        Called by the upload pages after the row is saved. Overwrites
        any file of the same name.

        Raises:
            ValueError: If `file_bytes` is None or empty. The file has
                then already been created (empty) on disk.
        """
        file_bytes = self.file_bytes

        with open(self.get_path(), 'wb') as file:
            if file_bytes is not None and len(file_bytes):
                file.write(file_bytes)
            else:
                raise ValueError("File cannot be empty.")

    def save_stream(self, stream: BinaryIO, chunk_size: int = 16 * 2**20):
        """Write the content of an open file to `user_data/`, in chunks.

        Meant for big files (several GB): unlike `save_bytes`, the
        content is never all in memory at once, nor copied. Overwrites
        any file of the same name. If it fails, the partly written file
        is deleted.

        Args:
            stream: An open binary file, e.g. Streamlit's `UploadedFile`.
                It is read from its start.
            chunk_size: Number of bytes read and written at a time.

        Raises:
            ValueError: If `stream` is empty.
        """
        stream.seek(0)
        try:
            with open(self.get_path(), 'wb') as file:
                shutil.copyfileobj(stream, file, chunk_size)
                if file.tell() == 0:
                    raise ValueError("File cannot be empty.")
        except BaseException:
            self.get_path().unlink(missing_ok=True)
            raise

    def download_bttn(self):
        """Draw a Streamlit download button for this file.

        Shows "_File missing_" instead if the file is not on disk.
        """
        file_bytes = self.file_bytes

        if file_bytes is None:
            st.write('_File missing_')
        else:
            st.download_button(
                label=self.label,
                data=file_bytes,
                file_name=self.download_file_name,
                icon=":material/download:",
            )

    @classmethod
    def label_is_taken(cls, label: str) -> bool:
        """Tell whether a row of this table already uses `label`.

        Args:
            label: The label to check.

        Returns:
            True if some row of this subclass's table has this label.
        """
        patterns = cls.select()
        labels = [p.label for p in patterns]
        return label in labels


class FilmModification(_BaseModel):
    """A process applied to a film after deposition.

    The process details are in a subtype row, chosen by `modif_type`:
    an `Annealing`, or an `Etching` (itself an `IonBeamEtching`,
    `WetEtching` or `LiftOffEtching`). See `modification_process`.

    Attributes:
        made_on: Day the modification was made. Not NULL.
        modif_number: Position of this modification in the film's
            history, starting at 0 for the first one. Not NULL. `save`
            and `delete_instance` shift the numbers of the later
            modifications.
        made_by_email: Email address of the person who made it. Not
            NULL.
        comment: Free comment. Can be NULL.
        modif_type: Kind of process, a `FilmModifType` value. Not NULL.
        film: Foreign key to the modified `Film`. Not NULL.
    """
    made_on = DateField()
    modif_number: int = cast(Any, IntegerField())
    made_by_email = CharField()
    comment = CharField(null=True)
    modif_type: FilmModifType = cast(Any, CharField())

    film: Film = cast(Any, ForeignKeyField(Film, on_delete='RESTRICT',
                                                  backref='modifs'))

    annealings: DependentBackref[Annealing]
    etchings: DependentBackref[Etching]
    characs: DependentBackref[Charac]

    log_db_write = True

    def __init__(self, *args, made_on: datetime | None = None,
                 modif_number: int | None = None,
                 made_by_email: str | None = None,
                 comment: str | None = None,
                 modif_type: FilmModifType | None = None,
                 film: Film | None = None,
                 **kwargs):
        """Create an unsaved film modification row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            made_on: See the class docstring.
            modif_number: See the class docstring.
            made_by_email: See the class docstring.
            comment: See the class docstring.
            modif_type: See the class docstring.
            film: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the annealing or etching subtype row, with its parts.

        See `_BaseModel.delete_parts`.
        """
        for a in self.annealings:
            a.delete_with_parts()
        for e in self.etchings:
            e.delete_with_parts()

    def save(self, shift_subsequent_modifs=True):  # noqa
        """Saves a film modification with its modif_number, and adds 1 to all
        modif_number attributes of subsequent film modifications.

        This makes room for the new modification in the numbering. The
        shift saves every modification whose number is at least this
        one's, in the same film. Only new rows shift the others. Writes
        `AppLog` rows.

        Args:
            shift_subsequent_modifs: False to save this row only, without
                shifting the others (used for the shifted rows
                themselves, to avoid an endless recursion).
        """
        # TODO Other bug: takes no `*args/**kwargs`, so `save_with_dependent(force_insert=True)`
        #   (the edit pattern from CLAUDE.md) would raise `TypeError`.
        #   `pages/edit_film_modif.py` doesn't use it: it updates this row
        #   and replaces only its parts.
        # Only a new row (no id yet) makes room: re-saving an existing row
        # must not renumber its successors.
        if shift_subsequent_modifs and self.get_id() is None:
            # Numbers are per film, so other films must stay untouched.
            for modif in (FilmModification.select()
                          .where(FilmModification.film == self.film)):
                if modif.modif_number >= self.modif_number:
                    modif.modif_number += 1
                    modif.save(shift_subsequent_modifs=False)
        super().save()

    def delete_instance(self, recursive: bool = False,
                        delete_nullable: bool = False,
                        *args, **kwargs):
        """Deletes a film modification, and subtracts 1 from the
        modif_number attributes of subsequent film modifications.

        (This docstring used to be a copy of `save`'s.) Like `save`, the
        shift applies to the same film only. Writes `AppLog` rows.

        Args:
            recursive: See Peewee's `Model.delete_instance`.
            delete_nullable: See Peewee's `Model.delete_instance`.
            *args: Passed on to Peewee's `Model.delete_instance`.
            **kwargs: Passed on to Peewee's `Model.delete_instance`.
        """
        for modif in (FilmModification.select()
                      .where(FilmModification.film == self.film)):
            if modif.modif_number >= self.modif_number:
                modif.modif_number -= 1
                modif.save(shift_subsequent_modifs=False)

        super().delete_instance(recursive, delete_nullable, *args, **kwargs)

    def modification_process(self) \
            -> (Annealing | WetEtching | LiftOffEtching | IonBeamEtching):
        """Return the subtype row holding the process details.

        Used by the inspect-library page.

        Returns:
            The `Annealing`, `WetEtching`, `IonBeamEtching` or
            `LiftOffEtching` matching `modif_type`. None for an unknown
            `modif_type`.
        """
        fmt = FilmModifType
        match self.modif_type:
            case fmt.ANNEALING:
                return self.annealings[0]
            case fmt.WET_ETCHING:
                return self.etchings[0].wet_etchings[0]
            case fmt.ION_BEAM_ETCHING:
                return self.etchings[0].ion_etchings[0]
            case fmt.LIFT_OFF:
                return self.etchings[0].lift_offs[0]

    @property
    def previous_modif(self) -> FilmModification|None:
        """The modification just before this one on the same film.

        None for the first modification (`modif_number` 0). Raises
        Peewee's `DoesNotExist` if the numbering has a gap.
        """
        if self.modif_number == 0:
            return None
        else:
            return FilmModification.get(
                (FilmModification.film == self.film) &
                (FilmModification.modif_number == self.modif_number - 1)
            )


class Annealing(_BaseModel):
    """Annealing parameters of one `FilmModification` (a subtype).

    The temperature profile is a list of `AnnealingStep`s, the points
    of a piecewise-linear temperature-versus-time curve.

    Attributes:
        pressure: Pressure at the start, in Pa (UI unit: mbar, see
            `StartPressureField`). Can be NULL.
        pumping_duration: Pumping time before heating, in s (UI unit:
            min, see `PumpingDurationField`). Can be NULL.
        furnace: Furnace used, a `Furnace` value. Can be NULL.
        film_modif: Foreign key to the modification. Unique, so a
            modification has at most one annealing row. Not NULL.
    """
    pressure = FloatField(null=True)
    pumping_duration = FloatField(null=True)
    furnace: Furnace | None = cast(Any, CharField(null=True))
    film_modif: FilmModification = cast(Any, ForeignKeyField(
        FilmModification, on_delete='RESTRICT', backref='annealings',
        unique=True,
    ))

    steps: DependentBackref[AnnealingStep]

    def __init__(self, *args, pumping_duration: float | None = None,
                 pressure: float | None = None,
                 furnace: Furnace | None = None,
                 film_modif: FilmModification | None = None,
                 **kwargs):
        """Create an unsaved annealing row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            pumping_duration: See the class docstring.
            pressure: See the class docstring.
            furnace: See the class docstring.
            film_modif: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the steps, with their atmospheres.

        See `_BaseModel.delete_parts`.
        """
        for s in self.steps:
            s.delete_with_parts()

    @property
    def temperatures(self) -> set[Quantity]:
        """The distinct step temperatures, as Pint quantities in K.

        Room-temperature steps count as `ROOM_TEMPERATURE_CELSIUS`.
        """
        return {s.temp_quantity for s in self.steps}

    @property
    def max_temperature(self) -> Quantity:
        """The highest step temperature, as a Pint quantity in K."""
        return max(self.temperatures)  # noqa Wrong warning.

    @property
    def ordered_steps(self):
        """The steps sorted by `timestamp`."""
        def key(step: AnnealingStep):
            """Sort key: the step's timestamp, in s.

            Args:
                step: The step to sort.

            Returns:
                Its timestamp.
            """
            return step.timestamp

        return sorted(self.steps, key=key)

    def save(self, *args, **kwargs):
        """Check the step profile, then save the row.

        The steps must already be attached (`self.steps`), as done by
        `save_with_dependent`.

        Args:
            *args: Passed on to `_BaseModel.save`.
            **kwargs: Passed on to `_BaseModel.save`.

        Raises:
            AssertionError: See `assert_valid_annealing`.
        """
        self.assert_valid_annealing()
        super().save(*args, **kwargs)

    @property
    def duration(self) -> float:
        """Total duration, in s: the timestamp of the last step.

        Raises AssertionError if the first or last step is not at room
        temperature.
        """
        steps = self.ordered_steps
        assert steps[0].is_room_temperature and steps[-1].is_room_temperature, (
            f"Annealing must start with and end with room temperature. Got "
            f"respectively {steps[0].temperature} and {steps[-1].temperature} "
            f"instead."
        )
        return steps[-1].timestamp

    def assert_valid_annealing(self):
        """Check that the step profile is a complete annealing.

        Raises:
            AssertionError: If there are fewer than 3 steps, if the
                first or last step is not at room temperature, or if
                the first step's timestamp is not 0.
        """
        steps = self.ordered_steps
        assert len(steps) >= 3, (
            "There must be at least 3 steps: initial (room temp.), "
            "aimed temp. state and end state (room temp. again).")
        assert steps[0].is_room_temperature and steps[-1].is_room_temperature, (
            'First and last steps must be at room temperature.')
        assert steps[0].timestamp == 0, "First step must have timestamp 0."

    def get_figure(self) -> Figure:
        """Plot the temperature profile.

        Returns:
            A Plotly figure, see `AnnealingStep.get_figure`.
        """
        return AnnealingStep.get_figure(self.steps)

    @property
    def title_db_value_input_fields(self):
        """`(title, DB value, field class)` for each displayed column.

        See `FilmLayer.title_db_value_input_fields`.
        """
        from pages.components.forms.new_film_modif.fields import StartPressureField, \
            PumpingDurationField, FurnaceField
        return [
            ('Pressure', self.pressure, StartPressureField),
            ('Pumping duration', self.pumping_duration, PumpingDurationField),
            ('Furnace', self.furnace, FurnaceField),
        ]

    def phase_stoichio_strings(self):
        """Describe the atmosphere of each phase.

        A phase is the time between two consecutive steps. Used by the
        inspect-library page.

        Returns:
            One string per phase: `'vacuum'`, or the gas composition
            (see `StoichioElement.to_str`).
        """
        stoichio_strings = []
        for i_, step in enumerate(self.steps):
            if i_ == 0:
                continue  # First step has no preceding atmosphere.
            if step.preceding_was_vacuum:
                stoichio_str = 'vacuum'
            else:
                stoichio_str = StoichioElement.to_str(step.preceding_atmosphere)
            stoichio_strings.append(stoichio_str)
        return stoichio_strings


class AnnealingStep(_BaseModel):
    """One point of an annealing's temperature-versus-time profile.

    Between two consecutive steps the temperature changes linearly (a
    "ramp"), or stays constant (a "plateau", see `is_plateau`). Each
    step except the first also stores the atmosphere of the phase that
    ends at it (`preceding_atmosphere`, `StoichioElement` rows).

    Attributes:
        timestamp: Time since the start of the annealing, in s (the
            form enters phase durations in s, see `PhaseDurationField`).
            0 for the first step. Not NULL.
        temperature: Temperature reached, in K (UI unit: °C, see
            `ReachedTempField`). Can be NULL; not used when
            `is_room_temperature` is True (see `temp_quantity`).
        is_room_temperature: Whether the step is at room temperature
            (`ROOM_TEMPERATURE_CELSIUS`). Not NULL.
        preceding_was_vacuum: Whether the phase ending at this step was
            under vacuum. NULL for the first step.
        annealing: Foreign key to the `Annealing`. Not NULL.
    """
    timestamp: float = cast(Any, FloatField())
    temperature = FloatField(null=True)
    is_room_temperature = BooleanField()
    preceding_was_vacuum: bool | None = cast(Any, BooleanField(null=True))

    annealing: Annealing = cast(Any, ForeignKeyField(
        Annealing, on_delete='RESTRICT', backref='steps'))

    preceding_atmosphere: DependentBackref[StoichioElement]

    def __init__(self, *args,
                 timestamp: float | None = None,
                 temperature: float | None = None,
                 is_room_temperature: bool | None = None,
                 preceding_was_vacuum: bool | None = None,
                 annealing: Annealing | None = None,
                 **kwargs):
        """Create an unsaved annealing step row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            timestamp: See the class docstring.
            temperature: See the class docstring.
            is_room_temperature: See the class docstring.
            preceding_was_vacuum: See the class docstring.
            annealing: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the composition rows of the preceding atmosphere.

        See `_BaseModel.delete_parts`.
        """
        for se in self.preceding_atmosphere:
            se.delete_with_parts()

    def is_plateau(self, previous_step: AnnealingStep) -> bool:
        """Tell whether the temperature is constant since `previous_step`.

        Used by the annealing form to rebuild its phases when editing.

        Args:
            previous_step: The step just before this one.

        Returns:
            True if both steps are at room temperature, or both have
            the same `temperature`.
        """
        both_room_temp = (self.is_room_temperature
                          and previous_step.is_room_temperature)
        if both_room_temp:
            return True
        else:
            if self.is_room_temperature or previous_step.is_room_temperature:
                return False  # Only one of the two is room temperature.
            else:
                return bool(self.temperature == previous_step.temperature)

    @classmethod
    def get_figure(cls, steps: list[AnnealingStep]) -> Figure:
        """Plot temperature against time for a list of steps.

        Times and temperatures are converted from the DB units (s, K)
        to the UI units of `PhaseDurationField` and `ReachedTempField`.

        Args:
            steps: The steps to plot, in time order. They can be unsaved
                (the new-modification page plots them before submit).

        Returns:
            A Plotly line chart with one marker per step.
        """
        from pages.components.forms.new_film_modif.fields import (PhaseDurationField,
                                                            ReachedTempField)
        timestamps = []
        time_ui_unit = PhaseDurationField.ui_unit
        for s in steps:
            quantity = ur.Quantity(s.timestamp, db_units.time)
            in_ui_unit = quantity.to(time_ui_unit).magnitude
            timestamps.append(in_ui_unit)

        temperatures = []
        temp_ui_unit = ReachedTempField.ui_unit
        for s in steps:
            if s.is_room_temperature:
                quantity = ur.Quantity(ROOM_TEMPERATURE_CELSIUS, ur.celsius)
            else:
                quantity = ur.Quantity(s.temperature, db_units.temperature)
            in_ui_unit = quantity.to(temp_ui_unit).magnitude
            temperatures.append(in_ui_unit)

        x_label = f'Time ({time_ui_unit:~P})'
        y_label = f'Temperature ({temp_ui_unit:~P})'

        df = DataFrame(zip(timestamps, temperatures),
                       columns=[x_label, y_label])

        return px.line(data_frame=df, x=x_label, y=y_label, markers=True)

    @property
    def temp_quantity(self) -> Quantity:
        """The step temperature, as a Pint quantity in K.

        Uses `ROOM_TEMPERATURE_CELSIUS` for room-temperature steps.
        """
        if self.is_room_temperature:
            room_temp = ur.Quantity(ROOM_TEMPERATURE_CELSIUS, ur.celsius)
            return room_temp.to(db_units.temperature)
        else:
            return ur.Quantity(self.temperature, db_units.temperature)


class Pattern(UserUploadedFile):
    """An uploaded pattern (lithography mask design) file, used by etchings.

    Uploaded on the new-pattern page, then picked by label in the
    etching forms. Columns: see `UserUploadedFile`.
    """
    etchings: DependentBackref[Etching]

    log_db_write = True

    def __init__(self, *args, label: str | None = None,
                 internal_file_name: str | None = None,
                 original_file_name: str | None = None,
                 upload_date: datetime | None = None,
                 **kwargs):
        """Create an unsaved pattern row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            label: See `UserUploadedFile`.
            internal_file_name: See `UserUploadedFile`.
            original_file_name: See `UserUploadedFile`.
            upload_date: See `UserUploadedFile`.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)


class Recipe(UserUploadedFile):
    """An uploaded etching recipe file, used by etchings.
    A recipe is a set of steps that describe a process (etching, for example).

    Uploaded on the new-recipe page, then picked by label in the
    etching forms. Columns: see `UserUploadedFile`.
    """
    etchings: DependentBackref[Etching]

    log_db_write = True

    def __init__(self, *args, label: str | None = None,
                 internal_file_name: str | None = None,
                 original_file_name: str | None = None,
                 upload_date: datetime | None = None,
                 **kwargs):
        """Create an unsaved recipe row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            label: See `UserUploadedFile`.
            internal_file_name: See `UserUploadedFile`.
            original_file_name: See `UserUploadedFile`.
            upload_date: See `UserUploadedFile`.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)


class Etching(_BaseModel):
    """Common part of an etching `FilmModification` (a subtype).

    The etching itself is in one more subtype row, chosen by the
    modification's `modif_type`: `IonBeamEtching`, `WetEtching` or
    `LiftOffEtching`.

    Attributes:
        has_a_pattern: Whether the etching used a pattern. Not NULL.
        film_modif: Foreign key to the modification. Unique, so a
            modification has at most one etching row. Not NULL.
        pattern: Foreign key to the `Pattern` file used. Can be NULL,
            even when `has_a_pattern` is True (none selected).
        recipe: Foreign key to the `Recipe` file used. Can be NULL.
    """
    has_a_pattern = BooleanField()

    film_modif: FilmModification = cast(Any, ForeignKeyField(
        FilmModification, on_delete='RESTRICT', backref='etchings',
        unique=True))
    pattern: Pattern | None = cast(Any, ForeignKeyField(
        Pattern, backref='etchings', on_delete='RESTRICT', null=True))
    recipe: Recipe | None = cast(Any, ForeignKeyField(
        Recipe, backref='etchings', on_delete='RESTRICT', null=True))

    ion_etchings: DependentBackref[IonBeamEtching]
    wet_etchings: DependentBackref[WetEtching]
    lift_offs: DependentBackref[LiftOffEtching]

    def __init__(self, *args,
                 has_a_pattern: bool | None = None,
                 film_modif: FilmModification | None = None,
                 pattern: Pattern | None = None,
                 recipe: Recipe | None = None,
                 **kwargs):
        """Create an unsaved etching row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            has_a_pattern: See the class docstring.
            film_modif: See the class docstring.
            pattern: See the class docstring.
            recipe: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the ion-beam, wet or lift-off subtype row.

        The `Pattern` and `Recipe` files are shared, so they are kept.
        See `_BaseModel.delete_parts`.
        """
        for ie in self.ion_etchings:
            ie.delete_with_parts()
        for we in self.wet_etchings:
            we.delete_with_parts()
        for lo in self.lift_offs:
            lo.delete_with_parts()


class LibraryFile(UserUploadedFile):
    """A general file uploaded for a `Library`.

    The data file of a characterization is not a `LibraryFile`: see
    `CharacFile`. Columns: see `UserUploadedFile`, plus `library`.

    Attributes:
        library: Foreign key to the `Library`. Not NULL.
    """
    library = ForeignKeyField(Library, backref='general_files')

    log_db_write = True

    def __init__(self, *args, label: str | None = None,
                 internal_file_name: str | None = None,
                 original_file_name: str | None = None,
                 upload_date: datetime | None = None,
                 library: Library | None = None,
                 **kwargs):
        """Create an unsaved library file row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            label: See `UserUploadedFile`.
            internal_file_name: See `UserUploadedFile`.
            original_file_name: See `UserUploadedFile`.
            upload_date: See `UserUploadedFile`.
            library: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)


class CharacFile(UserUploadedFile):
    """The data file of a `Charac` (e.g. the HDF5 file of an EDX).

    Each `CharacFile` belongs to exactly one `Charac`, which points to
    it (`Charac.file`) and deletes it with itself. It has no column of
    its own, only those of `UserUploadedFile`. It is not listed among
    the library's general files (see `LibraryFile`).

    Attributes:
        characs: Backref to the `Charac` using this file (a list of
            length 1 once the charac is saved). It is not a part: the
            charac owns the file, not the other way round (see
            `Charac.delete_related_files`).
    """
    log_db_write = True

    def __init__(self, *args, label: str | None = None,
                 internal_file_name: str | None = None,
                 original_file_name: str | None = None,
                 upload_date: datetime | None = None,
                 **kwargs):
        """Create an unsaved charac file row.

        Each keyword sets the column of the same name. The file bytes
        are not written: set `file_bytes`, then call `save_bytes`.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            label: See `UserUploadedFile`.
            internal_file_name: See `UserUploadedFile`.
            original_file_name: See `UserUploadedFile`.
            upload_date: See `UserUploadedFile`.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)


class IonBeamEtching(_BaseModel):
    """Ion beam etching parameters of an `Etching` (a subtype).

    The plasma gases are `PlasmaConstituent` rows. UI units are those
    of the field class named in brackets, in
    `components.forms.new_film_modif.fields`.

    Attributes:
        pre_etching_duration: Pre-etching duration, in s
            (`PreEtchDurationField`, s). Can be NULL.
        duration: Etching duration, in s (`IonDurationField`, s). Can
            be NULL.
        flow: Gas flow, in m³/s (`FlowField`, cm³/min). Can be NULL.
        incidence_angle: Beam incidence angle, in rad (`AngleField`,
            degree). Can be NULL.
        rotation: Sample rotation speed, in rad/s
            (`RotationSpeedField`, rpm). Can be NULL.
        power: Power, in W (`PowerField`, W). Can be NULL.
        start_pressure: Pressure at the start, in Pa
            (`StartPressureField`, mbar). Can be NULL.
        target_pressure: Aimed pressure, in Pa (`TargetPressureField`,
            mbar). Can be NULL.
        dc_grid_current: DC grid current, in A (`DcGridCurrentField`,
            A). Can be NULL.
        machine: Machine used, an `IbeMachine` value. Can be NULL.
        etching: Foreign key to the `Etching`. Unique, so an etching
            has at most one ion beam row. Not NULL.
    """
    pre_etching_duration = FloatField(null=True)
    duration = FloatField(null=True)
    flow = FloatField(null=True)
    incidence_angle = FloatField(null=True)
    rotation = FloatField(null=True)
    power = FloatField(null=True)
    start_pressure = FloatField(null=True)
    target_pressure = FloatField(null=True)
    dc_grid_current = FloatField(null=True)
    machine: IbeMachine | None = cast(Any, CharField(null=True))

    etching: Etching = cast(Any, ForeignKeyField(
        Etching, on_delete='RESTRICT', backref='ion_etchings',
        unique=True,
    ))

    constituents: DependentBackref[PlasmaConstituent]

    def __init__(self, *args,
                 duration: float | None = None,
                 flow: float | None = None,
                 incidence_angle: float | None = None,
                 rotation: float | None = None,
                 power: float | None = None,
                 start_pressure: float | None = None,
                 etching: Etching | None = None,
                 target_pressure: float | None = None,
                 pre_etching_duration: float | None = None,
                 dc_grid_current: float | None = None,
                 machine: IbeMachine | None = None,
                 **kwargs):
        """Create an unsaved ion beam etching row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            duration: See the class docstring.
            flow: See the class docstring.
            incidence_angle: See the class docstring.
            rotation: See the class docstring.
            power: See the class docstring.
            start_pressure: See the class docstring.
            etching: See the class docstring.
            target_pressure: See the class docstring.
            pre_etching_duration: See the class docstring.
            dc_grid_current: See the class docstring.
            machine: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the plasma constituents, with their compositions.

        See `_BaseModel.delete_parts`.
        """
        for c in self.constituents:
            c.delete_with_parts()

    def to_mixture_constituents(self) -> list[MixtureConstituent]:
        """Convert the plasma constituents for the edit form.

        Returns:
            One `MixtureConstituent` (proportion, composition string)
            per `PlasmaConstituent`.
        """
        return [
            MixtureConstituent(proportion=c.proportion, stoichio=c.stoichio_str)
            for c in self.constituents
        ]

    @property
    def title_db_value_input_fields(self):
        """`(title, DB value, field class)` for each displayed column.

        Only some columns are shown. See
        `FilmLayer.title_db_value_input_fields`.
        """
        from pages.components.forms.new_film_modif.fields import (
            IonDurationField, FlowField, AngleField, RotationSpeedField,
            PowerField,
            StartPressureField,
        )
        return [
            ('Duration', self.duration, IonDurationField),
            ('Flow', self.flow, FlowField),
            ('Incidence angle', self.incidence_angle, AngleField),
            ('Rotation', self.rotation, RotationSpeedField),
            ('Power', self.power, PowerField),
            ('Pressure', self.start_pressure, StartPressureField),
        ]


class PlasmaConstituent(_BaseModel):
    """One gas of an ion beam etching plasma, with its share.

    Its chemical composition is in `nominal_stoichio` (a list of
    `StoichioElement` rows).

    Attributes:
        proportion: Fraction of the plasma made of this gas, in (0, 1].
            The form normalizes the proportions so they sum to 1. Not
            NULL.
        ion_etching: Foreign key to the `IonBeamEtching`. Not NULL.
    """
    proportion: float = cast(Any, FloatField())

    ion_etching: IonBeamEtching = cast(Any, ForeignKeyField(
        IonBeamEtching, on_delete='RESTRICT', backref='constituents'))

    nominal_stoichio: DependentBackref[StoichioElement]

    def __init__(self, *args, proportion: float | None = None,
                 ion_etching: IonBeamEtching | None = None,
                 **kwargs):
        """Create an unsaved plasma constituent row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            proportion: See the class docstring.
            ion_etching: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the composition rows.

        See `_BaseModel.delete_parts`.
        """
        for se in self.nominal_stoichio:
            se.delete_with_parts()

    @property
    def stoichio_str(self):
        """The composition as a string, see `StoichioElement.to_str`."""
        return StoichioElement.to_str(self.nominal_stoichio)

    @classmethod
    def from_stoichio(cls, stoichio: str, proportion: float,
                      etching: IonBeamEtching) -> PlasmaConstituent:
        """Build an unsaved constituent with its composition rows.

        Args:
            stoichio: Composition string, parsed by
                `StoichioElement.from_str`.
            proportion: See the class docstring.
            etching: The ion beam etching it belongs to.

        Returns:
            The constituent, with `nominal_stoichio` filled in.

        Raises:
            AssertionError: If `proportion` is not in (0, 1].
        """
        assert 0 < proportion <= 1
        constituent = cls(
            proportion=proportion,
            ion_etching=etching,
        )
        field: ForeignKeyField = cast(Any, StoichioElement.plasma_constituent)
        stoichio = StoichioElement.from_str(
            stoichio,
            field,
            constituent,
        )
        constituent.nominal_stoichio = stoichio
        return constituent


class LiftOffEtching(_BaseModel):
    """Lift-off parameters of an `Etching` (a subtype).

    Attributes:
        used_ultrasound: Whether ultrasound was used. Can be NULL.
        ultrasound_config: Free description of the ultrasound settings.
            Can be NULL.
        etching: Foreign key to the `Etching`. Unique, so an etching
            has at most one lift-off row. Not NULL.
    """
    used_ultrasound = BooleanField(null=True)
    ultrasound_config = CharField(null=True)
    etching: Etching = cast(Any, ForeignKeyField(
        Etching, on_delete='RESTRICT', backref='lift_offs', unique=True,
    ))

    def __init__(self, *args, used_ultrasound: bool | None = None,
                 ultrasound_config: str | None = None,
                 etching: Etching | None = None, **kwargs):
        """Create an unsaved lift-off row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            used_ultrasound: See the class docstring.
            ultrasound_config: See the class docstring.
            etching: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass


class WetEtching(_BaseModel):
    """Wet (chemical) etching parameters of an `Etching` (a subtype).

    The solvents used, in order, are `EtchingSolvent` rows. UI units are
    those of the field class named in brackets, in
    `components.forms.new_film_modif.fields`.

    Attributes:
        hard_bake_temperature: Hard bake temperature, in K
            (`HardBakeTempField`, °C). Can be NULL.
        etching_duration: Time in the acid, in s
            (`AcidEtchingDurationField`, min). Can be NULL.
        development_duration: Development time, in s
            (`DevelopmentDurationField`, min). Can be NULL.
        used_ultrasound: Whether ultrasound was used. Can be NULL.
        ultrasound_config: Free description of the ultrasound settings.
            Can be NULL.
        base: Base used (`BaseField`). Can be NULL.
        acid: Acid used (`AcidField`). Can be NULL.
        acid_etching_depth_speed: Etching speed into the depth, in m/s
            (`EtchingDepthSpeedField`, µm/s). Can be NULL.
        acid_etching_lateral_speed: Lateral etching speed, in m/s
            (`EtchingLateralSpeedField`, µm/s). Can be NULL.
        etching: Foreign key to the `Etching`. Unique, so an etching
            has at most one wet etching row. Not NULL.
    """
    hard_bake_temperature = FloatField(null=True)
    etching_duration = FloatField(null=True)
    development_duration = FloatField(null=True)
    used_ultrasound = BooleanField(null=True)
    ultrasound_config = CharField(null=True)
    base = CharField(null=True)
    acid = CharField(null=True)
    acid_etching_depth_speed = FloatField(null=True)
    acid_etching_lateral_speed = FloatField(null=True)

    etching: Etching = cast(Any, ForeignKeyField(
        Etching, on_delete='RESTRICT', backref='wet_etchings', unique=True))

    solvents: DependentBackref[EtchingSolvent]

    def __init__(self, *args,
                 hard_bake_temperature: float | None = None,
                 etching_duration: float | None = None,
                 development_duration: float | None = None,
                 used_ultrasound: bool | None = None,
                 ultrasound_config: str | None = None,
                 base: str | None = None,
                 acid: str | None = None,
                 acid_etching_depth_speed: float | None = None,
                 acid_etching_lateral_speed: float | None = None,
                 etching: Etching | None = None,
                 **kwargs
                 ):
        """Create an unsaved wet etching row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            hard_bake_temperature: See the class docstring.
            etching_duration: See the class docstring.
            development_duration: See the class docstring.
            used_ultrasound: See the class docstring.
            ultrasound_config: See the class docstring.
            base: See the class docstring.
            acid: See the class docstring.
            acid_etching_depth_speed: See the class docstring.
            acid_etching_lateral_speed: See the class docstring.
            etching: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the solvent rows.

        See `_BaseModel.delete_parts`.
        """
        for s in self.solvents:
            s.delete_with_parts()

    @property
    def title_db_value_input_fields(self):
        """`(title, DB value, field class)` for each displayed column.

        The "Solvents" entry is a Markdown string listing the solvents
        (`**1.** *label* **2.** ...`), not a DB value. See
        `FilmLayer.title_db_value_input_fields`.
        """
        from pages.components.forms.new_film_modif.fields import (
            HardBakeTempField, AcidEtchingDurationField, UsedUltrasoundField,
            UltrasoundConfigField, EtchingDepthSpeedField,
            EtchingLateralSpeedField, BaseField, AcidField, SolventField,
        )
        solvent_str = ' '.join([f'**{s.step_idx + 1}.** *{s.label}*'
                                for s in self.solvents]) + '.'
        return [
            ('Hard bake temperature', self.hard_bake_temperature,
             HardBakeTempField),
            ('Duration', self.etching_duration, AcidEtchingDurationField),
            ('Used ultrasound', self.used_ultrasound, UsedUltrasoundField),
            ('Ultrasound config', self.ultrasound_config,
             UltrasoundConfigField),
            ('Base', self.base, BaseField),
            ('Acid', self.acid, AcidField),
            ('Solvents', solvent_str, SolventField),
            ('Etching depth speed', self.acid_etching_depth_speed,
             EtchingDepthSpeedField),
            ('Etching lateral speed', self.acid_etching_lateral_speed,
             EtchingLateralSpeedField),
        ]


class EtchingSolvent(_BaseModel):
    """One solvent used in a `WetEtching`, at a given position.

    Attributes:
        etching: Foreign key to the `WetEtching`. Not NULL.
        label: Name of the solvent (`SolventField`). Not NULL.
        step_idx: Position of this solvent in the sequence, starting at
            0 (displayed as 1). Not NULL.
    """
    etching: WetEtching = cast(Any, ForeignKeyField(
        WetEtching, on_delete='RESTRICT', backref='solvents'))
    label: str = cast(Any, CharField())
    step_idx: int = cast(Any, IntegerField())

    def __init__(self, *args, etching: WetEtching | None = None,
                 label: str | None = None,
                 step_idx: int | None = None, **kwargs):
        """Create an unsaved etching solvent row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            etching: See the class docstring.
            label: See the class docstring.
            step_idx: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass


class DeteriorationState(_BaseModel):
    """The state of a `Target` at a given date: photo and patches.

    A target wears out and gets new patches over time, so it has a list
    of dated states (`Target.states`). The patch polygons are given in
    pixel coordinates on the state's photo.

    Attributes:
        date: Date of the photo / state. Not NULL.
        made_by_email: Email of the person who recorded the state. Not
            NULL.
        length_per_px: Length of one photo pixel, in m per pixel (the
            form asks for a length in mm and the matching number of
            pixels). Can be NULL.
        calibration_factor_comment: Free text about the calibration
            factor (`CalibrationFactorField`). Can be NULL.
        comment: Free text. Can be NULL.
        pixel_coordinate_system: Convention of the pixel coordinates of
            the vertices (`PixelCoordinateSystem`). Can be NULL.
        target: Foreign key to the `Target`. Not NULL.
        patches: Backref to the `Patch`es on the target in this state.
        photos: Backref to the `TargetPhoto` (list of length 1).
        log_db_write: True, so every save and delete writes an
            `AppLog` row (needs a live Streamlit session).
    """
    date = DateField()
    made_by_email = CharField()
    length_per_px = FloatField(null=True)
    # TODO Relevant for triode only, should we fill it in the triode form? :
    calibration_factor_comment = CharField(null=True)
    comment = CharField(null=True)
    pixel_coordinate_system: PixelCoordinateSystem | None = cast(
        Any, CharField(null=True))

    target: Target = cast(Any, ForeignKeyField(
        Target, on_delete='RESTRICT', backref='states'))

    patches: DependentBackref[Patch]
    photos: DependentBackref[TargetPhoto]

    log_db_write = True

    def __init__(self, *args,
                 date: datetime,
                 length_per_px: float | None = None,
                 calibration_factor_comment: float | None = None,
                 comment: str | None = None,
                 pixel_coordinate_system: PixelCoordinateSystem | None = None,
                 target: Target | None = None,
                 made_by_email: str | None = None,
                 **kwargs):
        """Create an unsaved deterioration state.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            date: See the class docstring.
            length_per_px: See the class docstring.
            calibration_factor_comment: See the class docstring.
            comment: See the class docstring.
            pixel_coordinate_system: See the class docstring.
            target: See the class docstring.
            made_by_email: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the patches and the photo (and its file), recursively.

        See `_BaseModel.delete_parts`.
        """
        for p in self.patches:
            p.delete_with_parts()
        for p in self.photos:
            p.delete_with_parts()

    def libraries(self) -> set[Library]:
        """Find the libraries with a film layer made with this target.

        Note: this looks at all uses of the target, not only those made
        while the target was in this state.

        Returns:
            The libraries (empty set if none).
        """
        # TODO Fix the note above.
        uses = (
            TargetUse
            .select()
            .where(TargetUse.target == self.target)
        )
        libs = set()
        for use in uses:
            use: TargetUse
            lib = use.film_layer.film.library
            libs.add(lib)
        return libs

    @staticmethod
    def empty_figure():
        """Build an empty Plotly figure set up for photo pixel coordinates.

        The x axis is on top and the y axis points down, with equal
        scales, so that the origin is the top-left corner of the photo
        (see `PixelCoordinateSystem.PLOTLY`).

        Returns:
            The figure, with one empty trace.
        """
        return go.Figure(
            [Scatter()],
            layout=go.Layout(
                xaxis={'showgrid': True, 'side': 'top'},
                yaxis={'scaleanchor': 'x', 'autorange': 'reversed'},
            ),
        )

    def to_figure(self):
        """Draw the patches of this state as filled polygons.

        Shown next to the photo on the target inspection page.

        Returns:
            A Plotly figure, in pixel coordinates.
        """
        fig = self.empty_figure()
        for patch in self.patches:
            scatter = patch.to_scatter()
            fig.add_trace(scatter)
        return fig


class TargetPhoto(UserUploadedFile):
    """The uploaded photo of a target in a given `DeteriorationState`.

    Patch vertices are pixel coordinates on this photo.

    Attributes:
        target_state: Foreign key to the `DeteriorationState`. Unique
            (one photo per state). Not NULL.
        log_db_write: True, so every save and delete writes an
            `AppLog` row (needs a live Streamlit session).

    Other columns: see `UserUploadedFile`.
    """
    target_state: DeteriorationState = cast(
        Any, ForeignKeyField(
            DeteriorationState, backref='photos', on_delete='RESTRICT',
            unique=True)
    )

    log_db_write = True

    def __init__(self, *args, label: str | None = None,
                 internal_file_name: str | None = None,
                 original_file_name: str | None = None,
                 upload_date: datetime | None = None,
                 target_state: DeteriorationState | None = None, **kwargs):
        """Create an unsaved target photo row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            label: See `UserUploadedFile`.
            internal_file_name: See `UserUploadedFile`.
            original_file_name: See `UserUploadedFile`.
            upload_date: See `UserUploadedFile`.
            target_state: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)


class Patch(_BaseModel):
    """A piece of material placed on a target, to tune its composition.

    Its shape is a polygon on the state's photo (a disc is stored as a
    polygon with many vertices). Patches can overlap; the first one
    (`stack_idx` 0) is the "base patch", i.e. the target itself.

    Attributes:
        stack_idx: Position in the stack of patches, starting at 0 for
            the bottom (base) patch. Not NULL.
        deterioration_state: Foreign key to the `DeteriorationState`.
            Not NULL.
        stoichio: Backref to the `StoichioElement`s of the patch
            composition.
        vertices: Backref to the polygon `Vertex`es.
    """
    stack_idx = IntegerField()

    deterioration_state: DeteriorationState = cast(Any, ForeignKeyField(
        DeteriorationState, on_delete='RESTRICT', backref='patches'))

    stoichio: DependentBackref[StoichioElement]
    vertices: DependentBackref[Vertex]

    def __init__(self, *args, stack_idx: int | None = None,
                 deterioration_state: DeteriorationState | None = None,
                 **kwargs):
        """Create an unsaved patch.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            stack_idx: See the class docstring.
            deterioration_state: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def __str__(self):
        """Describe the patch by its stoichiometry.

        Returns:
            The description.
        """
        return f'Patch of stoichiometry {self.stoichio}'

    def delete_parts(self):
        """Delete the stoichiometry elements and the vertices.

        See `_BaseModel.delete_parts`.
        """
        for se in self.stoichio:
            se.delete_with_parts()
        for v in self.vertices:
            v.delete_with_parts()

    @classmethod
    def from_polygon(cls, stoichio_str: str,
                     vertices: VertexList,
                     stack_idx: int,
                     deterioration_state: DeteriorationState) \
            -> Patch:
        """Build an unsaved patch, with its composition and vertices.

        Called by `PatchForm.to_patch` in the target forms.

        Args:
            stoichio_str: Chemical formula, e.g. `'Fe2O3'`.
            vertices: Polygon vertices in pixel coordinates, in
                clockwise order.
            stack_idx: See the class docstring.
            deterioration_state: See the class docstring.

        Returns:
            The patch, with its `stoichio` and `vertices` parts set.
        """
        patch = cls(stack_idx=stack_idx,
                    deterioration_state=deterioration_state)
        fk_field: ForeignKeyField = cast(Any, StoichioElement.patch)
        patch.stoichio = StoichioElement.from_str(
            formula=stoichio_str,
            fk_field=fk_field,
            parent=patch,
        )
        patch.vertices = [
            Vertex(pixel_x=x, pixel_y=y, clockwise_rank=i, patch=patch)
            for i, (x, y) in enumerate(vertices)
        ]
        return patch

    @staticmethod
    def is_valid_formula(stoichio_str: str) -> tuple[bool, str]:
        """Check that a string is a valid chemical formula.

        Used by every stoichiometry form field (substrates, targets,
        libraries, film modifications), not only by patches.

        Args:
            stoichio_str: The formula typed by the user.

        Returns:
            `(ok, msg)`: whether the formula is valid, and an error
            message (empty if valid).
        """
        from logic.utils import letter_count
        for char in stoichio_str:
            if char not in alphanums + '.':
                return False, f"Character '{char}' not allowed."
        stoichio_dict = chemparse.parse_formula(stoichio_str)
        for element in stoichio_dict:
            if element not in ChemicalElement.all_short_str():
                return False, f"Unknown chemical element '{element}'."
        # If chemparse silently skipped some letters, the counts differ:
        if letter_count(str(stoichio_dict)) != letter_count(stoichio_str):
            return False, f"Invalid syntax."
        if letter_count(str(stoichio_str)) == 0:
            return False, f"Requires at least one chemical element."
        return True, ''

    def stoichio_str(self):
        """Give the chemical formula of this patch.

        Returns:
            The formula, e.g. `'Fe2O3'`.
        """
        return StoichioElement.to_str(self.stoichio)

    @staticmethod
    def rgb_color(stoichio_str: str) -> tuple[int, int, int]:
        """Pick a pseudo-random color that depends only on the formula.

        Args:
            stoichio_str: Chemical formula.

        Returns:
            `(r, g, b)`, each from 0 to 254.
        """
        # Seeding with the formula gives the same color for the same
        # composition, on every page and every run.
        rng = Random(stoichio_str)
        # TODO put 256 instead:
        r = rng.randrange(0, 255)
        g = rng.randrange(0, 255)
        b = rng.randrange(0, 255)
        return r, g, b

    def plotly_color(self, stoichio_str: str | None = None):
        """Give the patch color (see `rgb_color`) as a Plotly string.

        Args:
            stoichio_str: Formula to use; if None, this patch's one.

        Returns:
            A color string like `'rgba(12,34,56,1)'`.
        """
        if stoichio_str is None:
            stoichio_str = StoichioElement.to_str(self.stoichio)
        r, g, b = Patch.rgb_color(stoichio_str)
        return f'rgba({r},{g},{b},1)'

    @staticmethod
    def colored_rectangle_html(stoichio_str: str):
        """Build a small HTML rectangle in the color of a formula.

        Args:
            stoichio_str: Chemical formula.

        Returns:
            An HTML `<span>` string.
        """
        r, g, b = Patch.rgb_color(stoichio_str)
        return f'<span style="color:rgb({r},{g},{b})">▮</span>'

    def ordered_vertices(self) -> list[Vertex]:
        """Sort the vertices by `clockwise_rank`.

        Returns:
            The vertices, in clockwise order.
        """
        def get_rank(v: Vertex):
            """Give the sort key of a vertex.

            Args:
                v: The vertex.

            Returns:
                Its clockwise rank.
            """
            return int(v.clockwise_rank)  # noqa I don't understand the warning.

        return sorted(self.vertices, key=get_rank)

    # @staticmethod
    # def data_to_scatter(stoichio: str,
    #                     ordered_vertices: list[tuple[float, float]]) \
    #         -> Scatter:
    #     color = PatchModel.plotly_color()
    #     return polygon_patch_to_scatter(ordered_vertices, color_=color,
    #                                     name_=stoichio)

    def to_scatter(self):
        """Draw the patch as a filled polygon, in its formula's color.

        Returns:
            A Plotly `Scatter` trace, in pixel coordinates.
        """
        vertices = list(self.vertices)  # TODO use ordered instead?
        # Closing the polygon:
        vertices.append(vertices[0])
        stoichio_str = StoichioElement.to_str(self.stoichio)

        # Works because `Vertex.__iter__` yields (pixel_x, pixel_y):
        x_coords, y_coords = zip(*vertices)
        return Scatter(
            x=x_coords, y=y_coords,
            mode='lines',
            fill='toself',
            fillcolor=self.plotly_color(stoichio_str),
            opacity=1,
            line=dict(width=1, color='black'),
            showlegend=False,
            name=stoichio_str,
        )


class Vertex(_BaseModel):
    """One corner of a `Patch` polygon, in photo pixel coordinates.

    Attributes:
        pixel_x: Horizontal coordinate, in pixels (see
            `DeteriorationState.pixel_coordinate_system`). Not NULL.
        pixel_y: Vertical coordinate, in pixels. Not NULL.
        clockwise_rank: Position of the vertex along the polygon,
            starting at 0. Not NULL.
        patch: Foreign key to the `Patch`. Not NULL.
    """
    pixel_x: float = cast(Any, FloatField())
    pixel_y: float = cast(Any, FloatField())
    clockwise_rank = IntegerField()

    patch: Patch = cast(Any, ForeignKeyField(
        Patch, on_delete='RESTRICT', backref='vertices'))

    def __init__(self, *args, pixel_x: float | None = None,
                 pixel_y: float | None = None,
                 clockwise_rank: int | None = None,
                 patch: Patch | None = None, **kwargs):
        """Create an unsaved vertex.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            pixel_x: See the class docstring.
            pixel_y: See the class docstring.
            clockwise_rank: See the class docstring.
            patch: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass

    def __str__(self):
        """Format the vertex as `(x, y)`.

        Returns:
            The string.
        """
        return f'({self.pixel_x:g}, {self.pixel_y:g})'

    def __iter__(self):
        """Iterate over `(pixel_x, pixel_y)`, so `x, y = vertex` works.

        Returns:
            An iterator over the two coordinates.
        """
        return iter([self.pixel_x, self.pixel_y])


class TargetUse(_BaseModel):
    """Link saying that a `FilmLayer` was deposited with a `Target`.

    Attributes:
        target: Foreign key to the `Target`. Not NULL.
        film_layer: Foreign key to the `FilmLayer`. Not NULL.
    """
    target: Target = cast(Any, ForeignKeyField(Target, backref='uses'))
    film_layer: FilmLayer = cast(Any, ForeignKeyField(
        FilmLayer, on_delete='RESTRICT', backref='target_uses'))

    def __init__(self, *args, target: Target | None = None,
                 film_layer: FilmLayer | None = None,
                 **kwargs):
        """Create an unsaved target use.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            target: See the class docstring.
            film_layer: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass


class StoichioElement(_BaseModel):
    """One element of a chemical formula, e.g. `Fe2` in `Fe2O3`.

    Can be the stoichiometry of either of these foreign keys. Exactly
    one of them is expected to be set (not enforced by the DB); the
    others are NULL.

    Attributes:
        quantity: Number of atoms of the element in the formula (can be
            fractional). Not NULL.
        position_in_str: Position of the element in the formula string,
            starting at 0, so the formula can be rebuilt in order. Not
            NULL.
        element: Chemical element symbol (`ChemicalElement`). Not NULL.
        substrate_layer: Owner `SubstrateLayer`. Can be NULL.
        patch: Owner `Patch`. Can be NULL.
        film_layer: Owner `FilmLayer` (nominal composition). Can be
            NULL.
        annealing_step: Owner `AnnealingStep` (atmosphere before the
            step). Can be NULL.
        plasma_constituent: Owner `PlasmaConstituent`. Can be NULL.
    """
    quantity: float = cast(Any, FloatField())
    position_in_str = IntegerField()
    element: ChemicalElement = cast(Any, CharField())

    substrate_layer: SubstrateLayer | None = cast(Any, ForeignKeyField(
        SubstrateLayer, null=True, on_delete='RESTRICT',
        backref='stoichio'))
    patch: Patch | ForeignKeyField = ForeignKeyField(
        Patch, null=True, on_delete='RESTRICT',
        backref='stoichio')
    film_layer: FilmLayer | ForeignKeyField = ForeignKeyField(
        FilmLayer, null=True, on_delete='RESTRICT',
        backref='nominal_stoichio')
    annealing_step: AnnealingStep | ForeignKeyField = ForeignKeyField(
        AnnealingStep, null=True, on_delete='RESTRICT',
        backref='preceding_atmosphere')
    plasma_constituent: PlasmaConstituent | ForeignKeyField = ForeignKeyField(
        PlasmaConstituent, on_delete='RESTRICT', null=True,
        backref='nominal_stoichio')

    def __init__(self, *args,
                 quantity: float | None = None,
                 position_in_str: int | None = None,
                 element: ChemicalElement | None = None,
                 substrate_layer: SubstrateLayer | None = None,
                 patch: Patch | None = None,
                 film_layer: FilmLayer | None = None,
                 annealing: Annealing | None = None,
                 **kwargs):
        # TODO Missmatch with columns.
        """Create an unsaved stoichiometry element.

        Each keyword sets the column of the same name. `annealing_step`
        and `plasma_constituent` are not keywords here; they can still
        be passed through `**kwargs`, as `from_str` does.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            quantity: See the class docstring.
            position_in_str: See the class docstring.
            element: See the class docstring.
            substrate_layer: See the class docstring.
            patch: See the class docstring.
            film_layer: See the class docstring.
            annealing: Not a column of this model (see DOC_NOTES.md).
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass

    @classmethod
    def from_str(cls, formula: str, fk_field: ForeignKeyField,
                 parent: _BaseModel
                 ) -> list[StoichioElement]:
        """Parse a chemical formula into unsaved elements.

        Args:
            formula: Chemical formula, e.g. `'Fe2O3'`. Should have been
                checked with `Patch.is_valid_formula`.
            fk_field: The foreign key column that points to the owner,
                e.g. `StoichioElement.patch`.
            parent: The owner row (unsaved is fine).

        Returns:
            One element per chemical element, in formula order.
        """
        parsed = chemparse.parse_formula(formula)
        elements = [
            StoichioElement(
                quantity=quantity,
                position_in_str=i,
                element=ChemicalElement(short_name),
                # Sets whichever owner column `fk_field` is:
                **{fk_field.name: parent}
            )
            for i, (short_name, quantity) in enumerate(parsed.items())
        ]
        return elements

    def __str__(self):
        """Format the element as in a formula, e.g. `Fe2` or `O`.

        Returns:
            The symbol, followed by the quantity if it is above 1.
        """
        if self.quantity > 1:  # noqa
            return f'{self.element}{self.quantity:g}'
        else:
            return f'{self.element}'

    @staticmethod
    def to_str(elements: list[StoichioElement]) -> str:
        """Rebuild a chemical formula from its elements.

        Args:
            elements: The elements, in any order.

        Returns:
            The formula, elements sorted by `position_in_str`.
        """
        def key(element: StoichioElement):
            """Give the sort key of an element.

            Args:
                element: The element.

            Returns:
                Its position in the formula.
            """
            return int(element.position_in_str)  # noqa

        sorted_elements = sorted(elements, key=key)
        return ''.join([str(e) for e in sorted_elements])


class Charac(_BaseModel):
    """A characterization (measurement) made on a `Film`.

    Its kind is given by `type_`; only EDX has a subtype table (`Edx`).

    To add a new kind of characterization: add its subtype model (with
    a unique foreign key to `Charac`) and a `DependentBackref` list
    for it here, delete it in `delete_parts`, then register it in
    `CHARAC_TYPES` (`components/forms/new_charac/sub_forms.py`).

    Attributes:
        made_on: Date of the measurement. Not NULL.
        made_by_email: Email of the person who made it. Not NULL.
        comment: Free text. Can be NULL.
        type_: Kind of characterization (`CharacType`). Not NULL.
        film: Foreign key to the measured `Film`. Not NULL.
        last_modif: Foreign key to the last `FilmModification` made on
            the film before the measurement. NULL if the film was
            measured as deposited.
        file: Foreign key to the data `CharacFile`. Unique: the file
            belongs to this charac alone and is deleted with it. Not
            NULL.
        refs: Backref to the `CharacReference`s (other libraries that
            reuse this measurement).
        edxs: Backref to the `Edx` subtype (list of length 1 for EDX).
        log_db_write: False, so saves are not logged in `AppLog`.
    """
    made_on = DateField()
    made_by_email = CharField()
    comment = TextField(null=True)
    type_: CharacType = cast(Any, CharField())

    film: Film = cast(Any, ForeignKeyField(
        Film, on_delete='RESTRICT', backref='characs'))
    last_modif: FilmModification | None = cast(Any, ForeignKeyField(
        FilmModification, null=True, on_delete='RESTRICT', backref='characs'))
    file: CharacFile = cast(Any, ForeignKeyField(
        CharacFile, on_delete='RESTRICT', backref='characs', unique=True))

    refs: DependentBackref[CharacReference]
    edxs: DependentBackref[Edx]

    log_db_write: bool = False

    def __init__(self, *args,
                 made_on: datetime | None = None,
                 made_by_email: str | None = None,
                 comment: str | None = None,
                 type_: CharacType | None = None,
                 film: Film | None = None,
                 last_modif: FilmModification | None = None,
                 file: CharacFile | None = None,
                 **kwargs):
        """Create an unsaved characterization.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            made_on: See the class docstring.
            made_by_email: See the class docstring.
            comment: See the class docstring.
            type_: See the class docstring.
            film: See the class docstring.
            last_modif: See the class docstring.
            file: See the class docstring. It must be saved before this
                charac is.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the references and the EDX subtype, recursively.

        See `_BaseModel.delete_parts`.
        """
        for r in self.refs:
            r.delete_with_parts()
        self.delete_subtype_rows()

    def delete_subtype_rows(self):
        """Delete the subtype rows (e.g. the `Edx` and its elements).

        Unlike `delete_parts`, keeps the references: used when the data
        file is replaced, so the results are extracted again from the
        new file while other libraries keep pointing to this charac.
        Call it inside `with db.atomic():`.
        """
        for e in self.edxs:
            e.delete_with_parts()

    def delete_related_files(self):
        """Delete the data file (row and stored file) of this charac.

        Called by `delete_with_parts` once the charac row is deleted,
        which is when the `RESTRICT` foreign key `file` stops
        protecting the file row. The file is deleted for good: no other
        charac uses it. See `_BaseModel.delete_related_files`.
        """
        self.file.delete_with_parts()

    def referencing_libs(self) -> list[Library]:
        """List the libraries that reference this charac.

        Returns:
            The libraries of the `CharacReference`s, sorted by label.
            The library of the charac's own film is not included: it
            owns the charac, it does not reference it.
        """
        libs = {ref.lib.id: ref.lib for ref in self.refs}
        return sorted(libs.values(), key=lambda lib: lib.label)

    @property
    def edx(self):
        """The `Edx` subtype row (a property: read as `charac.edx`).

        Raises:
            IndexError: This charac has no EDX row.
        """
        return list(self.edxs)[0]

    @staticmethod
    def read_dataset_as_quantity(
            hdf5_dataset: h5py.Dataset) -> Quantity:
        """
        Read an hdf5 dataset and return an astropy quantity. Value is the
        value of the dataset,
        and unit is the unit specified in the attributes of the dataset.
        If no unit is present, use default "dimensionless" from astropy.
        :param hdf5_dataset: hdf5 dataset to be parsed
        :return: astropy.Quantity with unit from the attributes of the hdf5
        dataset
        """
        from astropy import units as u
        if not isinstance(hdf5_dataset, h5py.Dataset):
            raise TypeError(
                f"Passed dataset is of type {type(hdf5_dataset)}. "
                f"Only h5py.Dataset types are accepted")
        if "unit" in hdf5_dataset.attrs:
            value = hdf5_dataset[()]
            unit = u.Unit(hdf5_dataset.attrs["unit"])
        elif "units" in hdf5_dataset.attrs:
            value = hdf5_dataset[()]
            unit = u.Unit(hdf5_dataset.attrs["units"])
        else:
            value = hdf5_dataset[()]
            unit = u.Unit("")

        return astropy_to_pint(value * unit)

    @staticmethod
    def get_hdf5_datasets(hdf5_file, dataset_type):
        """
        :param hdf5_file: Root group from a library high-throughput HDF5 file
        :param dataset_type:
        :return:
        """
        if dataset_type == "all":
            return list(hdf5_file.keys())

        else:
            dataset_list = []
            for dataset, dataset_group in hdf5_file.items():
                if "HT_type" in dataset_group.attrs:
                    if dataset_type in dataset_group.attrs["HT_type"]:
                        dataset_list.append(dataset)

            return dataset_list

    def figures(self, size: int) -> list[Figure]:
        h5_path = self.file.get_path()
        try:
            open(h5_path, "r")
        except FileNotFoundError:
            return []
        to_heatmap_types = {
            CharacType.EDX: 'edx',
            CharacType.PROFILO: 'profil',
            CharacType.MOKE: 'moke',
        }
        heatmap_type = to_heatmap_types[self.type_]
        return make_heatmaps_from_hdf5(h5_path, heatmap_type, size)

class CharacReference(_BaseModel):
    """Link letting a `Library` reuse a `Charac` made on another film.

    Attributes:
        charac: Foreign key to the `Charac`. Not NULL.
        lib: Foreign key to the `Library` that reuses it. Not NULL.
    """
    charac: Charac = cast(Any, ForeignKeyField(
        Charac, on_delete='RESTRICT', backref='refs'))
    lib: Library = cast(Any, ForeignKeyField(
        Library, on_delete='RESTRICT', backref='refs'))

    def __init__(self, *args,
                 charac: Charac | None = None,
                 lib: Library | None = None,
                 **kwargs):
        """Create an unsaved characterization reference.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            charac: See the class docstring.
            lib: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass


class Edx(_BaseModel):
    """EDX subtype of a `Charac` (energy-dispersive X-ray spectroscopy).

    The values are read from the characterization's high-throughput
    HDF5 file (the `CharacFile`) by `from_hdf5`.

    Attributes:
        electron_energy: Primary electron beam energy, in J (read in
            keV from the HDF5 file). Not NULL.
        working_distance: Working distance, in m (read in mm). Not
            NULL.
        magnification: Microscope magnification, no unit. Not NULL.
        acquisition_duration: Acquisition real time, in s (read in
            ms). Not NULL.
        charac: Foreign key to the general `Charac` row. Not NULL.
        elements: Backref to one `ChemicalElementEdx` per element.
    """
    electron_energy: float = cast(Any, FloatField())
    working_distance: float = cast(Any, FloatField())
    magnification: float = cast(Any, FloatField())
    acquisition_duration: float = cast(Any, FloatField())

    charac: Charac = cast(Any, ForeignKeyField(Charac,
                                                      on_delete='RESTRICT',
                                                      backref='edxs'))

    elements: DependentBackref[ChemicalElementEdx]

    def __init__(self, *args,
                 electron_energy: float | None = None,
                 working_distance: float | None = None,
                 magnification: float | None = None,
                 acquisition_duration: float | None = None,
                 charac: Charac | None = None,
                 **kwargs):
        """Create an unsaved EDX row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            electron_energy: See the class docstring.
            working_distance: See the class docstring.
            magnification: See the class docstring.
            acquisition_duration: See the class docstring.
            charac: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Delete the per-element results.

        See `_BaseModel.delete_parts`.
        """
        for e in self.elements:
            e.delete_with_parts()

    @property
    def electron_energy_quantity(self) -> Quantity|None:
        """`electron_energy` as a quantity in keV (the unit shown)."""
        return from_db_unit(self.electron_energy, ur.keV)

    @property
    def working_distance_quantity(self) -> Quantity|None:
        """`working_distance` as a quantity in mm (the unit shown)."""
        return from_db_unit(self.working_distance, ur.mm)

    @property
    def acquisition_duration_quantity(self) -> Quantity|None:
        """`acquisition_duration` as a quantity in ms (the unit shown)."""
        return from_db_unit(self.acquisition_duration, ur.ms)

    @staticmethod
    def get_hdf5_datasets(hdf5_file, dataset_type):
        """List the datasets of an HDF5 file, optionally of one type.

        An HDF5 file is a tree of "groups" (like folders) holding data;
        each top-level group here is one dataset, whose `HT_type`
        attribute says what measurement it holds.

        Args:
            hdf5_file: Root group from a library high-throughput HDF5
                file.
            dataset_type: `'all'`, or a type to look for in each
                group's `HT_type` attribute (e.g. `'edx'`).

        Returns:
            The names of the matching top-level groups.
        """
        if dataset_type == "all":
            return list(hdf5_file.keys())

        else:
            dataset_list = []
            for dataset, dataset_group in hdf5_file.items():
                if "HT_type" in dataset_group.attrs:
                    if dataset_type in dataset_group.attrs["HT_type"]:
                        dataset_list.append(dataset)

            return dataset_list

    @classmethod
    def read_hdf5(cls, source: Path | BinaryIO,
                  progress: Callable[[int, int], None] | None = None) -> dict:
        """Read the EDX data of a high-throughput HDF5 file.

        Reads the instrument settings of the first position of the
        EDX dataset, and, for each element, the min, max and mean
        atomic percent over all positions. Nothing is written to the DB.
        The result only holds plain Python values, so it can be cached
        (`st.cache_data`) and given to `from_parsed` later.

        The files are big (several GB, mostly spectra), and there is one
        small result per element and per position, so what costs time is
        the number of reads, not the file size: the hot loop uses
        h5py's low-level interface, which is about 4 times faster than
        `dataset[()]` (tested on 3000 positions). Never copy the file
        before calling this: pass the open file, or its path.

        Args:
            source: Path of the HDF5 file, or an open binary file (for
                instance the `UploadedFile` of the file picker). It is
                read from its start.
            progress: Called now and then as `progress(positions_read,
                positions_total)`, e.g. to move a progress bar. About
                100 calls in all.

        Returns:
            A dictionary with two keys: `'settings'` (the keyword
            arguments of `Edx`, in SI units) and `'elements'` (the
            dictionary expected by `ChemicalElementEdx.from_dict`).

        Raises:
            OSError: `source` is not an HDF5 file.
            FileNotFoundError: No EDX dataset in the file.
            FileExistsError: More than one EDX dataset in the file.
            KeyError: The expected groups are missing from the file.
            ValueError: A setting has a unit of the wrong dimension.
        """
        cls.check_can_parse(source)
        if not isinstance(source, Path):
            # `check_can_parse` read the file object.
            source.seek(0)
        with h5py.File(source, "r") as hdf5_file:
            dataset_list = cls.get_hdf5_datasets(hdf5_file,
                                                 dataset_type="edx")
            edx_group = hdf5_file[dataset_list[0]]
            positions_group = edx_group['positions']
            reference_instrument_group = positions_group[
                f"{list(positions_group.keys())[0]}/instrument"]

            primary_energy = Charac.read_dataset_as_quantity(
                reference_instrument_group["ESMAHeader/PrimaryEnergy"])
            working_distance = Charac.read_dataset_as_quantity(
                reference_instrument_group["ESMAHeader/WorkingDistance"])
            magnification = Charac.read_dataset_as_quantity(
                reference_instrument_group["ESMAHeader/Magnification"])
            # The file gives no unit for the real time; it is in ms.
            acquisition_time = ur.Quantity(float(
                reference_instrument_group[
                    "SpectrumHardwareHeader/RealTime"][()]), ur.ms)

            # Without a check, a wrong unit in the file would be stored
            # as if it were the right one.
            for name, quantity, dimension in [
                ('PrimaryEnergy', primary_energy, '[energy]'),
                ('WorkingDistance', working_distance, '[length]'),
                ('Magnification', magnification, '[]'),
            ]:
                if not quantity.check(dimension):
                    raise ValueError(
                        f"{name} has unit '{quantity.units}', which does "
                        f"not match the expected dimension {dimension}.")

            results_dict = dict()
            position_names = list(positions_group)
            n_positions = len(position_names)
            step = max(1, n_positions // 100)
            # Reused for every read: a 0-d array receives one number.
            buffer = np.empty((), dtype='f8')
            for i_position, position in enumerate(position_names):
                if progress is not None and i_position % step == 0:
                    progress(i_position, n_positions)
                results_group = positions_group[f"{position}/results"]
                for element in results_group:
                    if element == "TRTResult":
                        continue
                    element_symbol = element.split(" ")[1].strip()
                    entry = results_dict.get(element_symbol)
                    value = cls._read_atom_percent(
                        results_group, element, buffer)

                    if (value is not None and entry is not None
                            and entry["quantified"]):
                        entry["min"] = min(entry["min"], value)
                        entry["max"] = max(entry["max"], value)
                        entry["sum"] += value
                        entry["count"] += 1
                    elif value is None and entry is not None:
                        continue  # Nothing new about this element.
                    else:
                        # First position where this element has a result
                        # (or a first result after being only detected).
                        x_line = results_group[element]["XLine"][()]
                        if isinstance(x_line, bytes):  # Text read as bytes.
                            x_line = x_line.decode()
                        if value is None:
                            results_dict[element_symbol] = {
                                "min": None, "max": None, "sum": None,
                                "count": None, "Xline": x_line,
                                "quantified": False}
                        else:
                            results_dict[element_symbol] = {
                                "min": value, "max": value, "sum": value,
                                "count": 1, "Xline": x_line,
                                "quantified": True}
            if progress is not None:
                progress(n_positions, n_positions)

        return {
            'settings': {
                'electron_energy': float(to_db_magnitude(primary_energy)),
                'working_distance': float(to_db_magnitude(working_distance)),
                'magnification': float(to_db_magnitude(magnification)),
                'acquisition_duration': float(
                    to_db_magnitude(acquisition_time)),
            },
            'elements': results_dict,
        }

    @staticmethod
    def _read_atom_percent(results_group: h5py.Group, element: str,
                           buffer: np.ndarray) -> float | None:
        """Read the atomic percent of one element at one position.

        Uses h5py's low-level interface, which skips the creation of the
        `Dataset` object that `group[...][()]` builds for every read.

        Args:
            results_group: The `results` group of the position.
            element: Name of the element's group in `results_group`.
            buffer: A 0-d float64 array to read into (reused by the
                caller, to avoid allocating one per read).

        Returns:
            The atomic percent, or None if the element has no
            `AtomPercent` at this position (detected, not quantified).
        """
        try:
            dataset_id = h5py.h5d.open(
                results_group.id, f"{element}/AtomPercent".encode())
        except KeyError:
            return None
        if dataset_id.shape == ():
            dataset_id.read(h5py.h5s.ALL, h5py.h5s.ALL, buffer)
            return float(buffer)
        # Unusual shape, e.g. (1,): let h5py handle it.
        return float(np.ravel(h5py.Dataset(dataset_id)[()])[0])

    @classmethod
    def from_parsed(cls, charac: Charac, parsed: dict) -> Edx:
        """Build an unsaved EDX row, with its elements, from parsed data.

        Args:
            charac: The characterization it's linked to.
            parsed: What `read_hdf5` returned.

        Returns:
            The unsaved `Edx`, with its `ChemicalElementEdx` parts
            attached in `elements`.
        """
        edx = cls(**parsed['settings'], charac=charac)
        elements = ChemicalElementEdx.from_dict(parsed['elements'])
        # Peewee gives each element the id of its EDX when it is saved,
        # but only if the unsaved object was set as its foreign key.
        for element in elements:
            element.edx = edx
        edx.elements = elements
        return edx

    @classmethod
    def from_hdf5(cls, charac: Charac, source: Path | BinaryIO,
                  progress: Callable[[int, int], None] | None = None) -> Edx:
        """Build an unsaved EDX row from a high-throughput HDF5 file.

        Args:
            charac: The characterization it's linked to.
            source: See `read_hdf5`.
            progress: See `read_hdf5`.

        Returns:
            The unsaved `Edx` (see `from_parsed`).

        Raises:
            Exception: Those of `read_hdf5`.
        """
        return cls.from_parsed(charac, cls.read_hdf5(source, progress))

    @staticmethod
    def check_can_parse(source: Path | BinaryIO):
        """Check that an HDF5 file has exactly one EDX dataset.

        Args:
            source: Path of the HDF5 file, or an open binary file. A
                file object is left at an unknown position.

        Raises:
            OSError: `source` is not an HDF5 file.
            FileNotFoundError: No EDX dataset in the file.
            FileExistsError: More than one EDX dataset in the file.
        """
        with h5py.File(source, "r") as hdf5_file:
            # Get all EDX type HDF5 datasets
            dataset_list = Charac.get_hdf5_datasets(hdf5_file,
                                                    dataset_type="edx")
            # If no datasets, raise error
            if len(dataset_list) == 0:
                raise FileNotFoundError("No EDX dataset found in the file.")
            # If more than one dataset, raise error
            elif len(dataset_list) > 1:
                raise FileExistsError(
                    "Several EDX datasets found in the file.")


class ChemicalElementEdx(_BaseModel):
    """EDX result for one chemical element, over all measured positions.

    Attributes:
        element: Chemical element symbol (`ChemicalElement`). Not NULL.
        min_atom_percent: Lowest atomic percent over the positions, in
            %. NULL if not quantified.
        max_atom_percent: Highest atomic percent, in %. NULL if not
            quantified.
        mean_atom_percent: Mean atomic percent, in %. NULL if not
            quantified.
        quantified: Whether the software gave an atomic percent for
            this element (False: detected only). Not NULL.
        x_line: X-ray line family used (`XLine`). Not NULL.
        edx: Foreign key to the `Edx`. Not NULL.
    """
    element: ChemicalElement = cast(Any, CharField())
    min_atom_percent = FloatField(null=True)
    max_atom_percent = FloatField(null=True)
    mean_atom_percent = FloatField(null=True)
    quantified = BooleanField()
    x_line: XLine = cast(Any, CharField())

    edx: Edx = cast(Any, ForeignKeyField(Edx, on_delete='RESTRICT',
                                                backref='elements'))

    def __init__(self, *args,
                 element: ChemicalElement | None = None,
                 min_atom_percent: float | None = None,
                 max_atom_percent: float | None = None,
                 mean_atom_percent: float | None = None,
                 quantified: bool | None = None,
                 x_line: XLine | None = None,
                 edx: Edx | None = None,
                 **kwargs):
        """Create an unsaved EDX element result.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            element: See the class docstring.
            min_atom_percent: See the class docstring.
            max_atom_percent: See the class docstring.
            mean_atom_percent: See the class docstring.
            quantified: See the class docstring.
            x_line: See the class docstring.
            edx: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    def delete_parts(self):
        """Do nothing: this model has no parts.

        See `_BaseModel.delete_parts`.
        """
        pass

    @classmethod
    def from_dict(cls, elements_dict: dict) -> list[Self]:
        """Build unsaved element results from `Edx.read_hdf5`'s dict.

        Args:
            elements_dict: Element symbol → dict with keys `min`, `max`,
                `sum`, `count`, `Xline` and `quantified`. For an element
                that was detected but not quantified, `min`, `max`, `sum`
                and `count` are None.

        Returns:
            One unsaved row per element, without `edx` set.
        """
        return_list = []
        for element in elements_dict:
            if elements_dict[element]["quantified"]:
                mean = (elements_dict[element]["sum"]
                        / elements_dict[element]["count"])
            else:
                mean = None
            element_class = cls(
                element=element,
                min_atom_percent=elements_dict[element]["min"],
                max_atom_percent=elements_dict[element]["max"],
                mean_atom_percent=mean,
                quantified=elements_dict[element]["quantified"],
                x_line=elements_dict[element]["Xline"],
            )
            return_list.append(element_class)
        return return_list


class AppMetadata(_BaseModel):
    """Table with only one row (class with only one instance), also called
    'a singleton'.

    Loaded at import time by `logic.meta_data_init`. Holds the schedule
    of backups and problem checks used by `init_page`.

    Attributes:
        is_the_only_row: Always True. Being unique, this column stops
            the DB from ever holding a second row. Not NULL.
        db_units_description: Text explaining the DB units, for people
            reading the DB file directly. Not NULL.
        next_backup_at: When the next Restic backup is due. Not NULL.
        next_problem_check_at: When the next integrity check is due.
            Not NULL.
        current_app_version: `APP_VERSION` of the app that last saved
            this row. Not NULL.
    """
    is_the_only_row = BooleanField(
        unique=True, constraints=[Check('is_the_only_row = TRUE')])
    db_units_description = TextField()
    next_backup_at = DateTimeField()
    next_problem_check_at = DateTimeField()
    current_app_version = IntegerField()

    def __init__(self, *args,
                 is_the_only_row: bool = True,
                 db_units_description: str = db_units_explanation,
                 next_backup_at: datetime | None = None,
                 next_problem_check_at: datetime | None = None,
                 current_app_version: int | None = None,
                 **kwargs):
        """Create an unsaved metadata row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            is_the_only_row: See the class docstring.
            db_units_description: See the class docstring.
            next_backup_at: See the class docstring.
            next_problem_check_at: See the class docstring.
            current_app_version: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    @classmethod
    def get_or_new(cls):
        """Load the metadata row, or build a new one if there is none.

        A new row is not saved here. It asks for a backup now and a
        problem check after `PROBLEM_CHECK_INTERVAL`.

        Returns:
            The metadata row.
        """
        try:
            return cls.get()
        except DoesNotExist:
            return cls(
                next_backup_at=datetime.now(),
                next_problem_check_at=datetime.now() + PROBLEM_CHECK_INTERVAL,
                current_app_version=APP_VERSION,
            )

    def save(self, force_insert: bool = False, only: list | None = None,
             *args, **kwargs):
        """Save the row, stamping it with the running `APP_VERSION`.

        Args:
            force_insert: See Peewee's `Model.save`.
            only: See Peewee's `Model.save`.
            *args: Passed on to Peewee's `Model.save`.
            **kwargs: Passed on to Peewee's `Model.save`.
        """
        self.current_app_version = APP_VERSION
        super().save(force_insert=force_insert, only=only, *args, **kwargs)


class AppLog(_BaseModel):
    """Table with logs about various app event.

    Rows come from DB writes of models with `log_db_write`, from the
    periodic problem check and from other app events. Shown on the logs page;
    unread warnings and unsolved critical events are counted on the
    home page.

    Attributes:
        timestamp: When the event last happened. Not NULL.
        ip_address: IP address of the browser that caused it. Can be
            NULL.
        email_in_cookies: Last email used in that browser (from the
            cookies, small values stored by the browser). Can be NULL.
        notify: Whether the event should be counted in the home page
            notifications. Not NULL.
        marked_read: Whether a user marked it as read. Not NULL.
        marked_solved: Whether a user marked it as solved. Not NULL.
        severity: `LogSeverity`. Not NULL.
        event_type: `EventType`. Not NULL.
        event_description: Text of the event. Unique, so the same event
            is stored once and its row is refreshed (see `save`). Not
            NULL.
    """
    timestamp = DateTimeField()
    ip_address = cast(Any, CharField(null=True))
    email_in_cookies = cast(Any, CharField(null=True))
    notify = BooleanField()
    marked_read = BooleanField()
    marked_solved = BooleanField()
    severity: LogSeverity = cast(Any, CharField())
    event_type: EventType = cast(Any, CharField())
    event_description = TextField(unique=True)  # Don't log info twice.

    def __init__(self, *args, timestamp: datetime | None = None,
                 ip_address: str | None = None,
                 email_in_cookies: str | None = None,
                 notify: bool | None = None, marked_read: bool | None = None,
                 marked_solved: bool | None = None,
                 severity: LogSeverity | None = None,
                 event_type: str | None = None,
                 event_description: str | None = None, **kwargs):
        """Create an unsaved log row.

        Each keyword sets the column of the same name.

        Args:
            *args: Passed on to Peewee's `Model.__init__`.
            timestamp: See the class docstring.
            ip_address: See the class docstring.
            email_in_cookies: See the class docstring.
            notify: See the class docstring.
            marked_read: See the class docstring.
            marked_solved: See the class docstring.
            severity: See the class docstring.
            event_type: See the class docstring.
            event_description: See the class docstring.
            **kwargs: Passed on to Peewee's `Model.__init__`.
        """
        model_kwargs = self.get_model_kwargs(locals())
        super().__init__(*args, **model_kwargs, **kwargs)

    @classmethod
    def save_new(cls,
                 event: Event,
                 marked_read: bool = False,
                 marked_solved: bool = False,
                 timestamp: datetime | None = None):
        """Log an event, with the current browser's IP and email.

        Needs a live Streamlit session: reads `st.context` and the
        browser cookies. Also prints the description to the console.
        Writes (or refreshes, see `save`) an `AppLog` row.

        Args:
            event: The event to log.
            marked_read: Initial value of `marked_read`.
            marked_solved: Initial value of `marked_solved`.
            timestamp: Event time; now if None.
        """
        # Imported here, not at the top, to avoid a circular import:
        # `cookie_init` itself imports `AppLog`.
        from logic.cookie_init import new_controller
        new_log = cls(
            timestamp=timestamp or datetime.now(),
            ip_address=st.context.ip_address,
            email_in_cookies=new_controller().get(Ck.LAST_EMAIL_USED),
            notify=event.notify,
            marked_read=marked_read,
            marked_solved=marked_solved,
            severity=event.severity,
            event_type=event.type,
            event_description=event.description,
        )
        print(new_log.event_description)
        new_log.save()

    @classmethod
    def filtered_query(cls, severities: list[LogSeverity] | None = None,
                       show_read=True, show_solved=True):
        """Build the query of logs shown on the logs page.

        Args:
            severities: Severities to keep; all if None.
            show_read: Whether to keep logs marked read.
            show_solved: Whether to keep logs marked solved.

        Returns:
            A Peewee query (not yet run), newest first.
        """
        if severities is None:
            severities = list(LogSeverity)
        query = (AppLog.select()
                 .order_by(AppLog.timestamp.desc())  # noqa Wrong warning.
                 .where(AppLog.severity.in_(severities))  # noqa Weird warning.
                 )
        if not show_read:
            query = query.where(AppLog.marked_read == False)
        if not show_solved:
            query = query.where(AppLog.marked_solved == False)

        return query

    def save(self, force_insert: bool = False, only: list | None = None,
             *args, **kwargs):
        """Save the log, or refresh the existing log with the same text.

        If the current app_log has the same description as an existing
        app_log, we skip the save process. However, we update some fields
        of the existing log, especially in order to display it as recent.
        `marked_read` and `marked_solved` of the existing log are kept.

        Args:
            force_insert: See Peewee's `Model.save`.
            only: See Peewee's `Model.save`.
            *args: Passed on to Peewee's `Model.save`.
            **kwargs: Passed on to Peewee's `Model.save`.
        """
        # Check for existing:
        similar_log_query = (
            AppLog.select()
            .where(AppLog.event_description == self.event_description)
            .where(AppLog.id != self.id)
        )
        if similar_log_query.exists():
            same_log: AppLog = similar_log_query.get()
            same_log.timestamp = self.timestamp
            same_log.ip_address = self.ip_address
            same_log.email_in_cookies = self.email_in_cookies
            same_log.notify = self.notify
            same_log.severity = self.severity
            same_log.event_type = self.event_type
            # Call Peewee's save directly, skipping this override, so
            # the existing row is updated without a new duplicate check.
            super(AppLog, same_log).save()
            return
        else:
            super().save(force_insert=force_insert, only=only, *args, **kwargs)

    @classmethod
    def unread_warning_notif_count(cls) -> int:
        """Count unread warnings that should notify, for the home page.

        Returns:
            The count.
        """
        return (AppLog.select()
                .where(AppLog.severity == LogSeverity.WARNING)
                .where(AppLog.marked_read == False)
                .where(AppLog.notify == True)
                .count())

    @classmethod
    def unsolved_critical_notif_count(cls) -> int:
        """Count unsolved critical events that should notify.

        Shown on the home page.

        Returns:
            The count.
        """
        return (AppLog.select()
                .where(AppLog.severity == LogSeverity.CRITICAL)
                .where(AppLog.marked_solved == False)
                .where(AppLog.notify == True)
                .count())


# Don't move to another file because it looks for classes in the same file:
@dataclass
class ModelCollection:
    """The list of all models of this module (see `dahu_db_models`).

    A dataclass: Python writes its `__init__` from the annotated
    attributes below.

    Attributes:
        models: Every model class, sorted by name.
        name_to_model: Class name → model class.
    """
    models: list[type[_BaseModel]]
    name_to_model: dict[str, type[_BaseModel]]

    @classmethod
    def from_current_module(cls):
        """Collect the `_BaseModel` subclasses defined or imported here.

        Names starting with an underscore (like `_BaseModel`) are left
        out.

        Returns:
            The collection.
        """
        def is_a_model(class_):
            """Tell whether an object of this module is a model class.

            Args:
                class_: Any object found in the module.

            Returns:
                True if it is a public `_BaseModel` subclass.
            """
            return (
                    inspect.isclass(class_)
                    and issubclass(class_, _BaseModel)
                    and not class_.__name__.startswith('_')
            )

        name_models = inspect.getmembers(sys.modules[__name__], is_a_model)
        return cls(
            models=[model for name, model in name_models],
            name_to_model={name: model for name, model in name_models},
        )

    def __iter__(self):
        """Iterate over the models, so `for m in dahu_db_models` works.

        Returns:
            An iterator over `models`.
        """
        return iter(self.models)


# Don't move to another file because it looks for classes in the same file:
dahu_db_models = ModelCollection.from_current_module()
