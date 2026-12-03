# Copyright (c) 2024, IRIS-HEP
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# * Redistributions of source code must retain the above copyright notice, this
#   list of conditions and the following disclaimer.
#
# * Redistributions in binary form must reproduce the above copyright notice,
#   this list of conditions and the following disclaimer in the documentation
#   and/or other materials provided with the distribution.
#
# * Neither the name of the copyright holder nor the names of its
#   contributors may be used to endorse or promote products derived from
#   this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
from functools import wraps

from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential_jitter,
    Retrying,
    before_sleep_log,
)
import logging

# This is the default timeout settings for requests. It represents the time to make a
# connection and then the time to wait for a response.
REQUEST_TIMEOUT = (1.5, None)


# Use this decorator on all functions that wrap requests to
# servicex microservices.
def servicex_retry(max_attempts=3, wait_min=0.1, wait_max=30):
    def decorator(func):
        @retry(
            reraise=True,
            stop=stop_after_attempt(max_attempts),
            wait=wait_exponential_jitter(initial=wait_min, max=wait_max),
        )
        @wraps(func)
        def wrapper(*args, **kwargs):
            return func(*args, **kwargs)

        return wrapper

    return decorator


# Alternative if we do not want to decorate a function
def get_retryer(
    max_attempts: int = 3,
    wait_min: float = 0.1,
    wait_max: float = 30,
    multiplier: int = 2,
    reraise: bool = True,
    logger: logging.Logger | None = None,
):

    _logger: logging.Logger = (
        logger if logger is not None else logging.getLogger(__name__)
    )
    retryer = Retrying(
        stop=stop_after_attempt(max_attempts),
        wait=wait_exponential_jitter(
            initial=wait_min, max=wait_max, exp_base=multiplier
        ),
        reraise=reraise,
        before_sleep=before_sleep_log(_logger, logging.WARNING),
    )
    return retryer
