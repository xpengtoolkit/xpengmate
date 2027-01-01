EVConduit charge sessions retain the supplier-reported battery-side and input-side
kWh independently. Missing is not zero. The optional decimated curve preserves
observed relative seconds, port kW, state of charge, signed **pack** amperes and
pack volts in one source-labelled JSONB row per owned session. Nulls and gaps
remain visible; timestamps do not imply continuous coverage. No battery-current
sign convention or continuous sampling cadence has been verified for this API.
Matching field names in raw XPENG exports do not establish those semantics.

Consequently this importer does not synthesize TeslaMate charge samples or
infer cumulative pack energy, phases, charger volts or charger amps. The API
and legacy importer reject ambiguous or invalid measurements before replacing
data. Limits: at most 86,400 time points per curve and at most five numeric
channels; only recognized numeric fields are stored, never full API responses.
The rollback refuses to drop a nonempty raw-curve table. Back it up before
any explicit removal. Existing native samples and prior rows are not backfilled.
