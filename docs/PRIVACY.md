# Privacy and Data Handling

Last reviewed: 3 December 2026

## 1. Purpose and scope

This document describes the data that acestor processes, where that data is stored and sent, and the responsibilities of an organisation that deploys it. It covers the software in this repository. It does not describe any particular deployment and is not legal advice.

## 2. Data processed

| Data | Used by | Contains personal data |
|---|---|---|
| Aggregated case counts (date, administrative unit, count) | All pipelines | No |
| Case-level records | Preparation pipeline only | Possibly, depending on what the deploying organisation supplies |
| Administrative boundaries | All pipelines | No |
| Weather data | Preparation and forecasting pipelines | No |
| Forecasts, maps and reports | Outputs | No |

## 3. Data minimisation

acestor requires only a date and an administrative unit for each case. It runs on aggregated counts or on de-identified case-level records. Where case-level records are supplied, the preparation pipeline reduces them to counts by unit and date, and the forecasting models use those counts only. No personal data appears in any output.

## 4. Roles and responsibilities

The deploying organisation determines what data is processed and for what purpose. It is responsible for the lawful basis of that processing, for agreements with data providers, and for compliance with the law that applies to it.

## 5. Applicable law

In India, the processing of digital personal data is governed by the Digital Personal Data Protection (DPDP) Act, 2023 and the DPDP Rules, 2025. Compliance with the DPDP Act rests with the deploying organisation. acestor is designed to support it: the software needs no personal data to produce a forecast, and none appears in its outputs. Deployments in other countries are subject to the data protection law of that country.

## 6. Data sent to third-party services

acestor sends data outside the deployment only for the purposes below.

| Service | Purpose | Data sent | Default |
|---|---|---|---|
| Open-Meteo | Weather history for each administrative unit | Coordinates of each unit | On when weather download is enabled |
| Copernicus Climate Data Store | Alternative weather source | Geographic area of the units | Off |
| Google Geocoding API | Placing a case in a unit when its record has no unit code | The address columns named in the configuration, normally the patient's residential address | Off |

No case data is sent to the weather services. Storage, dashboard and email destinations are chosen by the deploying organisation and are part of its own deployment.

## 7. Storage and retention

| Stored item | Location | Retention |
|---|---|---|
| Case-level records fetched from a source system | Local staging folder | Kept until the deploying organisation deletes them |
| Geocoding cache, when geocoding is enabled | Local cache file, holding each address sent and the coordinates returned | Kept until the deploying organisation deletes it |
| Prepared counts and weather | Prepared-data folder | Kept for later runs |
| Run outputs and logs | Artifacts storage | Kept until the deploying organisation deletes them |

acestor does not delete or encrypt stored data on its own. Retention periods and encryption at rest are set by the deploying organisation.

## 8. Security measures in the software

- Credentials are read from environment variables and are not stored in configuration files.
- Data, cache and output folders and the environment file are excluded from version control and from container images.
- The web interface supports password authentication, which is active when both credentials are configured.

## 9. Recommended controls for deployments

1. Supply aggregated counts, or case-level records that hold only the date and the unit.
2. Where records must remain linkable for duplicate checks, replace identifiers with a keyed hash before the data is supplied.
3. Configure the web interface credentials and restrict network access to the host.
4. Encrypt storage that holds case-level records, and delete staged records once counts are prepared.
5. Keep geocoding disabled unless the data agreement permits sending patient addresses to the provider.

## 10. Contact

Questions about data handling: onehealth@artpark.in
