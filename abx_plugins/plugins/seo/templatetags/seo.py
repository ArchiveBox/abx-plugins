from django import template
from ..metadata import social_metadata

register = template.Library()
register.simple_tag(social_metadata, takes_context=True)
