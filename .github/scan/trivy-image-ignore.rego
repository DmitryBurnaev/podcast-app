package trivy

# Uncompressed Python 3.14.10 Alpine 3.25 layer IDs verified on both service images.
python_base_layers := {
    "sha256:6fa3317481ef5c36b70aefa47afc0e0a5dada79869be83e7487ccb4dee49ec30", # linux/amd64
    "sha256:e00871e415e21dd6609c8022666687a30a661e4a2bd50b694fec3184f6b1c90b", # linux/arm64
}

setuptools_sbom_findings := {"CVE-2025-47273", "CVE-2026-59890", "GHSA-xmj3-9gf7-h52w"}

ignore {
    input.Type == "vulnerability"
    input.PkgName == "setuptools"
    input.InstalledVersion == "70.3.0"
    input.PkgIdentifier.PURL == "pkg:pypi/setuptools@70.3.0"
    input.PkgIdentifier.BOMRef == "pkg:pypi/setuptools@70.3.0"
    object.get(input, "PkgPath", "") == ""
    input.Layer.DiffID == python_base_layers[_]
    input.VulnerabilityID == setuptools_sbom_findings[_]
}
