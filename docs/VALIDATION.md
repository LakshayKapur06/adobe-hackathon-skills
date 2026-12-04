# Validation

The audit tests the facts it collected and the conclusions drawn from those facts. The fixture suite covers storefronts, documentation and publishing, JavaScript shells, minimal sites, and sites with crawler restrictions. The check gate runs those fixtures beside the focused rule and schema tests.

During the original review, a person checked eleven findings from six sampled sites using saved source, rendered DOM and crawler responses. Two conclusions required rule changes. A self-declared crawler user agent alone could not establish that verified crawler traffic was blocked (ACC-006). The absence of organization markup on a documentation subdomain could not establish that the organization lacked it on the main domain (IDM-001). Both patterns have regression coverage. The sample was used for tuning and its results apply to the reviewed pages and findings.
