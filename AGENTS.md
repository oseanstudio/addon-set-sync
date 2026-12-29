# Addon Set Sync releases

Publish each completed version update to GitHub Releases. Keep the versions
in `addon_set_sync/blender_manifest.toml` and `addon_set_sync/__init__.py`
in sync. Validate the ZIP, then push the release commit and its matching
`vX.Y.Z` tag. The tag starts the release workflow. Confirm that it publishes
the versioned ZIP before handing the update back.
