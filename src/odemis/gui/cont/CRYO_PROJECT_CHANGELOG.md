# Cryo Project Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.2] - 2026-12-08

### Added
- Section `overview_corrections`: the exact correction of each correlated overview image, one entry per image:
  ```json
  {"filename": "1-overview.ome.tiff", "in_file_index": 0,
   "metadata": {"Centre position cor": [1e-6, -2e-6], "Rotation cor": 0.01, "Pixel size cor": [1.0, 1.0]},
   "reference": [{"filename": "2-overview.ome.tiff", "in_file_index": 1}]}
  ```
  Filenames are relative to the project directory. `metadata` is the correction as Odemis metadata, and
  `reference` the images (typically FM) the image was aligned to.
- Section `frame_corrections`: the correction of the images without exact correction, one entry per pair of
  frames (acquisition type and posture of a set of images). It is the stage registration error between the
  moving and the reference frames, from the last correlation:
  ```json
  {"moving": {"acquisition_type": "Electron microscope", "posture": "SEM IMAGING"},
   "reference": {"acquisition_type": "Fluorescence", "posture": "FM IMAGING"},
   "metadata": {"Centre position cor": [1e-6, -2e-6], "Rotation cor": 0.01, "Pixel size cor": [1.0, 1.0]},
   "pivot": [1e-3, 2e-3]}
  ```
  `pivot` is the uncorrected centre (m) of the image the correction was taken from.
- Projects of older versions are loaded with no corrections.

## [1.1] - 2026-10-14

### Added
- Feature `system_state`: the hardware settings recorded with the milling reference image.

## [1.0] - 2026-04-22

### Added
- Initial release:
  - Adopt `features.json`
    - Add section for images
  - Add section for overview images
