"""Page for uploading a file (any format) to a library.

The library is chosen by the `lib_id` query parameter (a `name=value`
pair after the `?` of the URL, see `IdType.LIB`). On confirm, the
`LibraryFile` row is saved (with an `AppLog` row) and the file is
written to `user_data/`, in one transaction (a group of DB writes that
either all succeed or are all cancelled). Unlike patterns and recipes,
the label need not be unique.
"""
from time import sleep

import streamlit as st

from pages.components.forms.base_classes import FileUploadForm
from pages.components.general import init_page, current_params, \
    switch_to_submit_successful
from logic.constants import IdType
from logic.lab_modelization.base_classes import db
from logic.lab_modelization.db_models import Library, LibraryFile
from logic.page_list import pages

init_page(pages.new_lib_file_upload)
lib_id = current_params()[IdType.LIB]
lib: Library = Library.get_by_id(lib_id)


st.header(f'New File for {lib.label}')
form = FileUploadForm(default_file=None)
if st.button('Confirm', disabled=not form.is_valid):
    lib_file = LibraryFile(
        label=form.label,
        internal_file_name=LibraryFile.new_internal_file_name(
            form.label, form.original_file_name),
        original_file_name=form.original_file_name,
        upload_date=form.upload_date,
        library=lib,
    )
    lib_file.file_bytes = form.file_bytes
    with db.atomic():
        lib_file.save()
        lib_file.save_bytes()
    # Reason for the 0.1 s pause unknown (see DOC_NOTES.md).
    sleep(.1)
    # No page to go back to: the next page only offers Home (see
    # DOC_NOTES.md).
    switch_to_submit_successful()