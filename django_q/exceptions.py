class TimeoutException(SystemExit):
    """
    Exception for when a worker takes too long to complete a task
    Raising SystemExit will make sure the function terminates gracefully.
    """

    pass


class ScheduleArgumentsError(ValueError):
    """
    The arguments of a schedule can not be stored, or can not be read back.
    The message has the position and the type of the problem, never the value, which
    can be personal data.
    """
