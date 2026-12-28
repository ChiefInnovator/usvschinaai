/* Expand shared model records for the existing leaderboard/archive renderers. */
(function (root) {
    const AppContract = root.AppContract || (typeof require !== 'undefined' && require('./preconditions.js'));
    const catalogs = new Map();
    function hydrate(data, catalog) {
            AppContract.check("hydrate", arguments, ["mapping", "mapping"]);
        if (data.schemaVersion !== 2) return data;
        const result = {...data, history: data.history.map(snapshot => {
            const teams = {};
            for (const [country, rows] of Object.entries(snapshot.teams)) {
                teams[country] = rows.map(ref => {
                    const model = catalog.models[ref.modelId];
                    const profile = model && model.profiles[ref.profileId];
                    if (!profile) throw new Error('Missing shared model/profile: modelId=' + ref.modelId + ', profileId=' + ref.profileId);
                    const row = {...profile, ...ref, _provenance: {}};
                    const activeWeights = snapshot.scoring?.avgIqWeights;
                    const components = activeWeights ? catalog.components.filter(component => Object.prototype.hasOwnProperty.call(activeWeights, component.column)) : catalog.components;
                    const day = new Date(snapshot.timestamp).toISOString().slice(0, 10);
                    const best = (record, id) => Object.entries(record.benchmarks[id] || {})
                        .filter(([, r]) => !r.excludedReason && r.availableFrom <= day)
                        .sort(([aid, a], [bid, b]) => b.score - a.score ||
                            a.availableFrom.localeCompare(b.availableFrom) || aid.localeCompare(bid))[0];
                    for (const component of components) {
                        const key = component.column;
                        row[key] = '—';
                        let found = best(model, component.id), inheritedFrom = null;
                        // No result of its own: fall back to the nearest previous version's.
                        for (const previousId of found ? [] : (model.predecessors || [])) {
                            const previous = catalog.models[previousId];
                            found = previous && best(previous, component.id);
                            if (found) { inheritedFrom = previous.name; break; }
                        }
                        if (found) {
                            const [id, r] = found;
                            row[key] = `${r.score}%`;
                            row._provenance[key] = {type: inheritedFrom ? 'inherited' : 'historical-evidence', url: r.source,
                                evidenceId: id, configuration: r.configuration,
                                availableFrom: r.availableFrom, retrievedAt: r.retrievedAt};
                            if (inheritedFrom) row._provenance[key].inheritedFrom = inheritedFrom;
                        }
                    }
                    return row;
                });
            }
            return {...snapshot, teams};
        })};
        return result;
    }
    async function expand(data) {
            AppContract.check("expand", arguments, ["mapping"]);
        if (data.schemaVersion !== 2) return data;
        const url = data.modelCatalog;
        if (!catalogs.has(url)) {
            catalogs.set(url, fetch(url).then(response => {
                if (!response.ok) throw new Error('Shared model catalog HTTP ' + response.status);
                return response.json();
            }).catch(error => { catalogs.delete(url); throw error; }));
        }
        try {
            return hydrate(data, await catalogs.get(url));
        } catch (error) {
            catalogs.delete(url);
            throw error;
        }
    }
    root.ModelStore = {hydrate, expand};
    if (typeof module !== 'undefined') module.exports = root.ModelStore;
})(typeof window !== 'undefined' ? window : globalThis);
