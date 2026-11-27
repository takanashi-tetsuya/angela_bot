"""Short-lived appraisals of contact on the avatar's own hit region."""
def appraise_touch(kind, reaction, focused):
    if focused and reaction == "startled":
        return "surprised", .84, 5.
    if kind == "drag" or reaction == "resist":
        return "confused", .55, 3.
    if reaction == "shy":
        return "happy", .38, 4.
    return "curious", .48, 4.
