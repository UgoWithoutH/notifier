"""Signalement des types de flux (transactions) inconnus d'une plateforme.

Quand un relevé contient un type que le code ne sait pas classer, il est
sinon rangé silencieusement dans un poste par défaut (bonus, intérêts...) ou
ignoré, ce qui fausse le XIRR / le rendement brut. `report_unknown_flow_types`
le trace en `log.warning` et envoie un e-mail, une seule fois par run pour
chaque (plateforme, type)."""

import logging

log = logging.getLogger(__name__)

_reported: set = set()


def report_unknown_flow_types(platform: str, unknown: dict) -> list:
    """`unknown` : {type inconnu: détail court (nombre de lignes, montant...)}.
    Retourne les types signalés par mail ce run-ci."""
    if not unknown:
        return []
    for flow_type, detail in unknown.items():
        log.warning("%s : type de flux inconnu %r (%s) - à classer dans le script.", platform, flow_type, detail)

    new = {t: d for t, d in unknown.items() if (platform, t) not in _reported}
    if not new:
        return []
    _reported.update((platform, t) for t in new)

    from shared.notifier import send_unknown_flow_types_email
    send_unknown_flow_types_email(platform, new)
    return list(new)
