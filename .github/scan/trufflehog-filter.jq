# The sentry-sdk 3.1.0 sdist SHA-256 in the root uv.lock is not a Sentry token.
# Review this exception when the locked artifact changes. Never suppress a
# verified credential, a different value, detector, or file.
select(
  (
    .DetectorName == "SentryToken" and
    .Verified == false and
    .Raw == "f1c58b825e0399a75b79b624011ad68df74569c4da6b7095d938d5b04639668b" and
    .SourceMetadata.Data.Filesystem.file == $lockfile
  ) | not
)
| {
    DetectorName,
    Verified,
    SourceMetadata: {
      Data: {
        Filesystem: {
          file: .SourceMetadata.Data.Filesystem.file,
          line: .SourceMetadata.Data.Filesystem.line
        }
      }
    }
  }
