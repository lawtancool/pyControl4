# pyControl4
[![PyPI version](https://badge.fury.io/py/pyControl4.svg)](https://badge.fury.io/py/pyControl4)[![Downloads](https://pepy.tech/badge/pycontrol4)](https://pepy.tech/project/pycontrol4)

[![CI](https://github.com/lawtancool/pyControl4/workflows/CI/badge.svg)](https://github.com/lawtancool/pyControl4/actions?query=workflow%3ACI)[![pdoc](https://github.com/lawtancool/pyControl4/workflows/pdoc/badge.svg)](https://github.com/lawtancool/pyControl4/actions?query=workflow%3Apdoc)[![PyPI Release](https://github.com/lawtancool/pyControl4/workflows/PyPI%20Release/badge.svg)](https://github.com/lawtancool/pyControl4/actions?query=workflow%3A%22PyPI+Release%22)


An asynchronous library to interact with Control4 systems through their built-in REST API. 

This is known to work on controllers with OS 2.10+ and OS 3.0+. Controllers with OS 2.9 or earlier lack support for the Websocket connection feature of this library.

Auto-generated function documentation can be found at <https://lawtancool.github.io/pyControl4>

For those who are looking for a pre-built solution for controlling their devices, this library is implemented in the [official Home Assistant Control4 integration](https://www.home-assistant.io/integrations/control4/).

## Usage example
```python
from pyControl4.account import C4Account
from pyControl4.director import C4Director
from pyControl4.light import C4Light
from pyControl4.scene import C4AdvancedLighting
import asyncio

username = ""
password = ""

ip = "192.168.1.25"

"""Authenticate with Control4 account"""
account = C4Account(username, password)
asyncio.run(account.get_account_bearer_token())

"""Get and print controller name"""
account_controllers = asyncio.run(account.get_account_controllers())
print(account_controllers["controllerCommonName"])

"""Get bearer token to communicate with controller locally"""
director_bearer_token = asyncio.run(
    account.get_director_bearer_token(account_controllers["controllerCommonName"])
)["token"]

"""Create new C4Director instance"""
director = C4Director(ip, director_bearer_token)

"""Print all devices on the controller"""
print(asyncio.run(director.get_all_item_info()))

"""Create new C4Light instance"""
light = C4Light(director, 253)

"""Ramp light level to 10% over 10000ms"""
asyncio.run(light.ramp_to_level(10, 10000))

"""Print state of light"""
print(asyncio.run(light.get_state()))

"""Create new C4AdvancedLighting instance"""
advanced_lighting = C4AdvancedLighting(director)

"""Print the id and name of every lighting scene"""
for scene in asyncio.run(advanced_lighting.get_scenes()):
    print(scene["scene_id"], scene["name"])

"""Toggle a lighting scene between activated and deactivated"""
scene_id = ...  # Replace with one of the ids printed above
asyncio.run(advanced_lighting.toggle_scene(scene_id))
```

## Getting a director token without the cloud

The flow above gets the director bearer token from Control4's cloud API
(`apis.control4.com`), so it needs an internet connection. You can instead get
the token directly from the controller, which keeps working offline:

```python
from pyControl4.account import C4Account
from pyControl4.director import C4Director
import asyncio

ip = "192.168.1.25"

"""Use a local account on the controller, such as pro-installer.
Set its password in Composer Pro's Identity agent. The Control4
app/cloud account does NOT work here."""
account = C4Account("pro-installer", "your-pro-installer-password")
director_bearer_token = asyncio.run(
    account.get_director_bearer_token_local(ip, "pro-installer", "your-pro-installer-password")
)["token"]

director = C4Director(ip, director_bearer_token)
print(asyncio.run(director.get_all_item_info()))
```

`get_director_bearer_token_local` returns the same `{"token": ..., "validSeconds": ...}`
shape as `get_director_bearer_token`, so the rest of the usage is unchanged. The
token is still issued per controller and expires (usually after 24 hours), so
request a fresh one when it does.

## Contributing
Pull requests are welcome! Please lint your Python code with `flake8` and format it with [Black](https://pypi.org/project/black/).

## Disclaimer
This library is not affiliated with or endorsed by Control4. 
