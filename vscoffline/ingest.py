"""Shared helpers for ingesting extensions into the artifact tree.

Used by:
- sync.py at startup, to merge a mounted ``/artifacts-import/`` tree into the
  canonical ``/artifacts/`` tree.
- server.py, to accept .vsix uploads from the web UI.

Both paths converge on ``prune_to_latest`` which leaves at most one version
per identity (the highest by ``distutils.version.LooseVersion``) and rebuilds
``latest.json`` from the kept version's ``extension.json``.
"""

import json
import logging as log
import os
import re
import shutil
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from distutils.version import LooseVersion


ASSET_VSIX = 'Microsoft.VisualStudio.Services.VSIXPackage'
ASSET_MANIFEST = 'Microsoft.VisualStudio.Code.Manifest'
ASSET_ICON = 'Microsoft.VisualStudio.Services.Icons.Default'
ASSET_README = 'Microsoft.VisualStudio.Services.Content.Details'
ASSET_CHANGELOG = 'Microsoft.VisualStudio.Services.Content.Changelog'
ASSET_LICENSE = 'Microsoft.VisualStudio.Services.Content.License'
ASSET_SIGNATURE = 'Microsoft.VisualStudio.Services.VsixSignature'

_VSIX_NS = {'vsx': 'http://schemas.microsoft.com/developer/vsx-schema/2011'}
_README_CANDIDATES = ('extension/README.md', 'extension/readme.md', 'extension/Readme.md')
_CHANGELOG_CANDIDATES = ('extension/CHANGELOG.md', 'extension/changelog.md', 'extension/Changelog.md')
_LICENSE_CANDIDATES = (
    'extension/LICENSE', 'extension/LICENSE.md', 'extension/LICENSE.txt',
    'extension/license', 'extension/license.md', 'extension/license.txt',
)
_SIGNATURE_CANDIDATES = ('.signature.p7s', 'extension.signature.p7s')


class IngestError(Exception):
    pass


def ingest_vsix(vsix_path, artifacts_extensions_dir):
    """Unpack a .vsix into ``<artifacts_extensions_dir>/<identity>/<version>[/<targetPlatform>]``.

    Returns ``(identity, version)``. Caller is expected to invoke
    ``prune_to_latest`` on the identity dir afterwards.
    """
    metadata = _read_vsix_metadata(vsix_path)
    identity = f"{metadata['publisher']}.{metadata['name']}"
    version = metadata['version']
    target_platform = metadata.get('targetPlatform') or ''

    identity_dir = os.path.join(artifacts_extensions_dir, identity)
    version_dir = os.path.join(identity_dir, version)
    asset_dir = os.path.join(version_dir, target_platform) if target_platform else version_dir

    if os.path.exists(asset_dir):
        shutil.rmtree(asset_dir)
    os.makedirs(asset_dir, exist_ok=True)

    files_entries = []

    shutil.copy(vsix_path, os.path.join(asset_dir, ASSET_VSIX))
    files_entries.append({'assetType': ASSET_VSIX, 'source': ''})

    with zipfile.ZipFile(vsix_path, 'r') as zf:
        names = set(zf.namelist())

        if 'extension/package.json' in names:
            _extract_member(zf, 'extension/package.json', os.path.join(asset_dir, ASSET_MANIFEST))
            files_entries.append({'assetType': ASSET_MANIFEST, 'source': ''})

        icon_path = metadata.get('icon')
        if icon_path and icon_path in names:
            _extract_member(zf, icon_path, os.path.join(asset_dir, ASSET_ICON))
            files_entries.append({'assetType': ASSET_ICON, 'source': ''})

        for picked, asset_type in (
            (_pick(names, _README_CANDIDATES), ASSET_README),
            (_pick(names, _CHANGELOG_CANDIDATES), ASSET_CHANGELOG),
            (_pick(names, _LICENSE_CANDIDATES), ASSET_LICENSE),
            (_pick(names, _SIGNATURE_CANDIDATES), ASSET_SIGNATURE),
        ):
            if picked:
                _extract_member(zf, picked, os.path.join(asset_dir, asset_type))
                files_entries.append({'assetType': asset_type, 'source': ''})

    now_iso = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    version_entry = {
        'version': version,
        'flags': 'validated',
        'lastUpdated': now_iso,
        'files': files_entries,
        'properties': [],
        'assetUri': '',
        'fallbackAssetUri': '',
    }
    if target_platform:
        version_entry['targetPlatform'] = target_platform

    extension_doc = {
        'identity': identity,
        'extensionId': identity,
        'extensionName': metadata['name'],
        'displayName': metadata.get('displayName') or metadata['name'],
        'shortDescription': metadata.get('description') or '',
        'publisher': {
            'publisherName': metadata['publisher'],
            'displayName': metadata.get('publisherDisplayName') or metadata['publisher'],
        },
        'versions': [version_entry],
        'statistics': [],
        'lastUpdated': now_iso,
        'publishedDate': now_iso,
        'releaseDate': now_iso,
        'categories': metadata.get('categories') or [],
        'tags': metadata.get('tags') or [],
    }

    with open(os.path.join(version_dir, 'extension.json'), 'w') as fp:
        json.dump(extension_doc, fp, indent=4)

    return identity, version


def prune_to_latest(identity_dir):
    """Keep the highest-semver version subdir under ``identity_dir`` and rebuild
    ``latest.json`` from it. Returns the version string kept, or ``None`` if
    nothing is left.
    """
    if not os.path.isdir(identity_dir):
        return None

    candidates = []
    for entry in os.listdir(identity_dir):
        entry_path = os.path.join(identity_dir, entry)
        if not os.path.isdir(entry_path):
            continue
        try:
            candidates.append((LooseVersion(entry), entry, entry_path))
        except (TypeError, ValueError):
            continue

    if not candidates:
        return None

    candidates.sort(key=lambda c: c[0], reverse=True)
    keep_str, keep_path = candidates[0][1], candidates[0][2]

    for _, ver_str, ver_path in candidates[1:]:
        log.info(f'Pruning older version {identity_dir}/{ver_str}')
        shutil.rmtree(ver_path)

    ext_json_path = os.path.join(keep_path, 'extension.json')
    if not os.path.exists(ext_json_path):
        return keep_str

    with open(ext_json_path) as fp:
        ext = json.load(fp)
    with open(os.path.join(identity_dir, 'latest.json'), 'w') as fp:
        json.dump(ext, fp, indent=4)
    return keep_str


def merge_import_dir(import_root, artifacts_root):
    """Merge ``<import_root>/extensions/`` into ``<artifacts_root>/extensions/``.

    For each identity present in either tree, prune to the single highest
    version after copy. Returns the count of identities touched by the import.
    """
    import_ext = os.path.join(import_root, 'extensions')
    art_ext = os.path.join(artifacts_root, 'extensions')

    if not os.path.isdir(import_ext):
        log.info(f'No extensions subdir under import root {import_root}; skipping')
        return 0

    os.makedirs(art_ext, exist_ok=True)

    touched = set()
    for identity in os.listdir(import_ext):
        src_id_dir = os.path.join(import_ext, identity)
        if not os.path.isdir(src_id_dir):
            continue

        dst_id_dir = os.path.join(art_ext, identity)
        os.makedirs(dst_id_dir, exist_ok=True)

        for entry in os.listdir(src_id_dir):
            src = os.path.join(src_id_dir, entry)
            dst = os.path.join(dst_id_dir, entry)
            if os.path.isdir(src):
                # Version subdir: replace any existing copy so the import wins
                # bit-for-bit; prune_to_latest will pick a winner across all
                # versions afterward.
                if os.path.exists(dst):
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)
            elif entry == 'latest.json':
                # latest.json is regenerated by prune_to_latest, so skip the
                # import copy entirely.
                continue

        touched.add(identity)

    for identity in touched:
        prune_to_latest(os.path.join(art_ext, identity))

    log.info(f'Imported {len(touched)} extensions from {import_root}')
    return len(touched)


def _read_vsix_metadata(vsix_path):
    with zipfile.ZipFile(vsix_path, 'r') as zf:
        try:
            with zf.open('extension.vsixmanifest') as mf:
                tree = ET.parse(mf)
        except KeyError:
            raise IngestError('Uploaded file is missing extension.vsixmanifest; not a valid .vsix')

    root = tree.getroot()
    meta = root.find('vsx:Metadata', _VSIX_NS)
    if meta is None:
        raise IngestError('extension.vsixmanifest has no <Metadata>')
    ident = meta.find('vsx:Identity', _VSIX_NS)
    if ident is None:
        raise IngestError('extension.vsixmanifest has no <Identity>')

    publisher = ident.attrib.get('Publisher')
    name = ident.attrib.get('Id')
    version = ident.attrib.get('Version')
    target_platform = ident.attrib.get('TargetPlatform') or ''
    if not (publisher and name and version):
        raise IngestError('Identity element missing Publisher, Id, or Version attribute')

    if not _SAFE_NAME.match(publisher) or not _SAFE_NAME.match(name) or not _SAFE_VERSION.match(version):
        raise IngestError('Identity contains unsafe characters')

    categories_text = meta.findtext('vsx:Categories', default='', namespaces=_VSIX_NS) or ''
    tags_text = meta.findtext('vsx:Tags', default='', namespaces=_VSIX_NS) or ''

    return {
        'publisher': publisher,
        'name': name,
        'version': version,
        'targetPlatform': target_platform,
        'displayName': meta.findtext('vsx:DisplayName', default='', namespaces=_VSIX_NS) or '',
        'description': meta.findtext('vsx:Description', default='', namespaces=_VSIX_NS) or '',
        'icon': meta.findtext('vsx:Icon', default='', namespaces=_VSIX_NS) or '',
        'categories': [c.strip() for c in categories_text.split(',') if c.strip()],
        'tags': [t.strip() for t in tags_text.split(',') if t.strip()],
    }


_SAFE_NAME = re.compile(r'^[A-Za-z0-9._-]+$')
_SAFE_VERSION = re.compile(r'^[A-Za-z0-9._+-]+$')


def _extract_member(zf, member, dest_path):
    with zf.open(member) as src, open(dest_path, 'wb') as dst:
        shutil.copyfileobj(src, dst)


def _pick(names, candidates):
    for c in candidates:
        if c in names:
            return c
    return None
