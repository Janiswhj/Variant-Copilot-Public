# Third-party notices and use boundaries

This edition adapts the notices for the prepared-evidence distribution and its
synthetic notebook. It omits internal document locations and records. The
original project code and documentation remain subject to the accompanying
LICENSE, copyright © 2026 HONGJUN WANG to the extent of rights held. Use is
limited to non-commercial research and education. Clinical diagnosis, patient
management, clinical reporting and clinical decision workflows are excluded.

This edition preserves the supplied-evidence classifier. Changes to packaging,
guides, tests, CI and the notebook are distribution changes. No upstream
resource, project license or scientific approval is changed by this edition.
Keep copyright, license, attribution and applicable change notices with copies.
The project's restrictions apply only to original contributions. Third-party
terms, including independent rights in CC0 material, continue to apply.
No endorsement by any named organization or author is implied.

## Implementation and dependencies

The project implements the 2015 ACMG/AMP combining rules in Table 5 of
[Richards et al., Genetics in Medicine (2015)](https://doi.org/10.1038/gim.2015.30).
This is project code. The published article and tables are not redistributed.
Prepared input, storage, review, synthetic adapters and workflow code are
project contributions. A demonstration policy or fixture has no clinical authority.

Python and SQLite provide the runtime. Prepared VCF and VCF.gz support uses
[PyVCF3 1.0.3](https://pypi.org/project/PyVCF3/1.0.3/) installed separately.
The build uses [setuptools 75.3.2](https://pypi.org/project/setuptools/75.3.2/).
Their respective distribution licenses and notices apply. This distribution
does not vendor either dependency. CI uses separately hosted GitHub Actions.

The license drafting reference was the general structure of the
[MIT permission and warranty clauses](https://choosealicense.com/licenses/mit/).
The project uses its own source-available terms. It does not offer the MIT
commercial permission or claim an OSI-approved open-source license.

## ClinGen and other evidence sources

The prepared trial runs with evidence retrieval offline. Where users separately
obtain ClinVar, ClinGen, gnomAD or other data, they must check the exact
source, version, attribution requirements and intended use. A public URL
or a hash does not grant redistribution rights.

- Clinical Genome Resource (ClinGen). [Terms and suggested attribution](https://www.clinicalgenome.org/docs/terms-of-use/).
  ClinGen identifies its curated content as [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/).
  Preserve source identities, versions and access dates when citing it. See
  [Rehm et al., NEJM (2015)](https://doi.org/10.1056/NEJMsr1406261).
  Separate rights may apply to publications, attachments, marks and website
  assets. This distribution excludes expert assertion extracts and benchmark archives.
- ClinGen SVI [de novo PS2/PM6 guidance v1.1, 2021-05-05](https://www.clinicalgenome.org/site/assets/files/3461/svi_proposal_for_de_novo_criteria_v1_1.pdf),
  Tables 1 and 2, and [ClinGen SOP v3.2, section 9.5](https://clinicalgenome.org/site/assets/files/7438/variant_curation_sop_v3_2_oct_2022.pdf)
  informed research code. The supplied BS4, PM3/BP2, PP4, PS4, BS2, BP5 and PP1
  adapters do not distribute upstream scoring tables or patient pedigrees.
- Other references in the broader project included the ClinGen Epilepsy Sodium
  Channel VCEP SCN1A GN067 v2.0, the Phenylketonuria VCEP PAH GN006 v2.0
  ([record](https://doi.org/10.5281/zenodo.21421465)), SVI PM3 v1.0 and
  NCBI RefSeq NM_000277.3. Their specification attachments and gene-specific
  implementations are outside this distribution.
- Li W, Schneider AL, Scheffer IE (2021), [Defining Dravet syndrome](https://doi.org/10.1111/epi.17015),
  PMID 34338318, PMCID PMC9291974. The original XML carries a
  [CC BY-NC-ND 4.0](https://creativecommons.org/licenses/by-nc-nd/4.0/) notice.
  No article XML, adapted article or cohort data are included.

## Separately obtained resources

The following resources and upstream implementations are outside the bundle.
These notices preserve attribution for background references. Obtain applicable
rights before using a resource, its annotations or a derived representation.

- AAVC was reviewed separately under PolyForm Strict 1.0.0. No AAVC software,
  databases, installer or provider approval is supplied.
- Human Phenotype Ontology Consortium, HPO release v2026-09-01. See the
  [HPO license](https://hpo.jax.org/app/license) and
  [annotation documentation](https://obophenotype.github.io/human-phenotype-ontology/annotations/phenotype_hpoa/).
  Verify attribution, version display, source integrity, derived-data and
  contributor terms, including OMIM-derived annotations. Rights for mixed
  OMIM/ORPHA data and derived models remain unresolved.
- Orphadata Science: Free access data from Orphanet. © INSERM 1999.
  [ORDO 4.9](https://sciences.orphadata.com/ordo/) and qualifying direct
  Orphadata downloads carry [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
  This does not establish coverage for integrated HPO rows. Orphanet/Orphadata
  informed AI-assisted background review. Derived findings may differ from
  the source and Orphanet/Orphadata bears no responsibility for those outputs.
- UniProt Consortium, APP P05067 entry version 320, 2026-09-02.
  [UniProt terms and disclaimer](https://rest.uniprot.org/help/license)
  apply, including CC BY 4.0 for copyrightable database content. UniProt
  disclaims warranties and does not confer unrestricted patent or other rights.
- Mondo Disease Ontology, Monarch Initiative, v2026-10-06,
  [CC BY 4.0](https://github.com/monarch-initiative/mondo/blob/v2026-10-06/LICENSE).
  Retain attribution and identify modifications when applicable. No ontology
  files, disease annotations or trained phenotype models are included.
  Supplied-score code references Resnik information content and symmetric
  best-match aggregation. It does not confer scientific acceptance.
