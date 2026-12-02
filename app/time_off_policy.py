"""Manager time off is reviewed only by Brenda, regardless of stand scope.

Use verified WIW identities, since portal login emails can be placeholders and
names/emails can change. This does not grant administrative access.
"""
BRENDA_WIW_ID = 52936913
LEADERSHIP_WIW_IDS = {53073997, 53152214, 53200018, 53152298}  # Brayden, Jason, Erica, Luke


def is_brenda(user):
    return bool(user and user.active and user.role in ('manager','admin')
                and user.wiw_user_id == BRENDA_WIW_ID)


def requires_brenda(person):
    return bool(person and (person.role in ('manager','admin')
                           or person.wiw_user_id in LEADERSHIP_WIW_IDS))
