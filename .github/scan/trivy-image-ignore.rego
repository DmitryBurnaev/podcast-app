package trivy

# Uncompressed Python 3.14.11 Alpine 3.25 layer IDs verified on both service images.
python_base_layers := {
    "sha256:2facc86252090dc7585583a2a5e48509ef8a3afbc9f2493664d7120adb319669", # linux/amd64
    "sha256:319b25d02d19026736687b58b303e8970f6a09a387fbe013a6422bcbf8021505", # linux/arm64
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
