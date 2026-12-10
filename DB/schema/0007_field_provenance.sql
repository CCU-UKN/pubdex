-- Adds biblio.publications.field_provenance: for title, year and venue, the source that wrote the value, together with that value.
-- backward-compatible: yes
--
-- One object per field, written by the ingestion code in the statement that
-- writes the field:
--
--   {"title": {"source": "crossref", "value": "..."},
--    "year":  {"source": "orcid",    "value": 2024},
--    "venue": {"source": "crossref", "value": "..."}}
--
-- The source is a source family, as source_of_truth's tokens name them
-- (manual, crossref, orcid, semantic, openalex, dblp, datacite); an unknown
-- source is never recorded. Only a value the source supplied is recorded: a
-- value kept from the stored record, or passed back where the source has
-- none, keeps the entry it has.
--
-- A field's source holds only while its recorded value equals the value the
-- record holds. A writer that does not record provenance -- the code of an
-- earlier PubDex release after an image rollback, a statement typed by hand --
-- changes the value and leaves the recorded one behind, so the field's source
-- becomes unknown; a field it does not change keeps its source. NULL: nothing
-- recorded yet. Existing records gain entries at their next ingestion.
--
-- The column only adds: PubDex 0.3.0 and earlier neither read nor write it,
-- and the table's grants cover it.

ALTER TABLE biblio.publications ADD COLUMN field_provenance jsonb;

COMMENT ON COLUMN biblio.publications.field_provenance IS
  'Per field (title, year, venue): {"source": <source family>, "value": <the value written>}. '
  'The source holds only while value equals the column''s current value.';
