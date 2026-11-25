xqueue_watcher
==========

This is an implementation of a polling client and grader for the XQueue API, which the Open edX LMS serves at `/xqueue/`.

## Documentation

| Guide | Audience |
|-------|----------|
| [Operator Guide](docs/operators.md) | DevOps / platform engineers deploying xqueue-watcher |
| [Course Team Guide](docs/course-teams.md) | Course teams writing graders and testing locally |
| [Grader Interface Reference](docs/grader-interface.md) | Developers extending or customising the grading pipeline |

Overview
========

There are several components in a working XQueue Watcher service:
- **XQueue Watcher**: it polls the LMS continually for new submissions and grades them.
- **Submissions Handler**: when the watcher finds any new submission, it will be passed to the handler for grading. It is a generic handler that can be configured to work with different submissions through individual submission graders.
- **Individual Submission Grader**: each exercise or homework may specify its own "grader". This should map to a file on the server that usually specifies test cases or additional processing for the student submission.

Usually your server will look like this:
```
root/
├── xqueue-watcher/
│   ├── ... # xqueue-watcher repo, unchanged
│   └── ...
├── config/
│   ├── conf.d/
│   │   └── my-course.json
│   ├── logging.json
│   └── xqueue_servers.json   # named server references (keep out of version control)
└── my-course/
   ├── exercise1/
   │   ├── grader.py  # - per-exercise grader
   │   └── answer.py  # - if using JailedGrader
   ├── ...
   └── exercise2/
       ├── grader.py
       └── answer.py
```
Running XQueue Watcher:
======================

Usually you can run XQueue Watcher without making any changes. You should keep course-specific files in another folder like shown above, so that you can update xqueue_watcher anytime.

Install the requirements before running `xqueue_watcher`
```bash
cd xqueue-watcher/
make requirements
```

Now you're ready to run it.
```bash
python -m xqueue_watcher -d [path to the config directory, eg ../config]
```

Named LMS server references
---------------------------

LMS connection details (URL and credentials) can be defined once in
`xqueue_servers.json` and referenced by name from queue configs. This keeps
secrets out of course configuration files.

**`config/xqueue_servers.json`** — define one or more named servers:
```json
{
    "default": {
        "SERVER": "https://lms.example.com",
        "AUTH": ["uname", "pwd"]
    }
}
```

Queue configs in `conf.d` then use `SERVER_REF` instead of `SERVER`/`AUTH`:
```json
{
    "test-123": {
        "SERVER_REF": "default",
        "CONNECTIONS": 1,
        "HANDLERS": [
            {
                "HANDLER": "xqueue_watcher.grader.Grader",
                "KWARGS": {
                    "grader_root": "/path/to/course/graders/"
                }
            }
        ]
    }
}
```

`SERVER_REF` and `SERVER`/`AUTH` are mutually exclusive — a `ValueError` is
raised at startup if both are present in the same queue config.

Kubernetes
~~~~~~~~~~

`xqueue_servers.json` is designed to be delivered as a mounted Kubernetes
Secret, keeping credentials completely separate from the rest of the
configuration (which can live in a ConfigMap):

```yaml
# Secret — holds credentials
apiVersion: v1
kind: Secret
metadata:
  name: xqueue-servers
stringData:
  xqueue_servers.json: |
    {
      "default": {
        "SERVER": "https://lms.example.com",
        "AUTH": ["xqueue_watcher", "s3cr3t"]
      }
    }
```

```yaml
# Deployment — mount alongside the rest of the config
volumes:
  - name: xqueue-servers
    secret:
      secretName: xqueue-servers
volumeMounts:
  - name: xqueue-servers
    mountPath: /config/xqueue_servers.json
    subPath: xqueue_servers.json
```

The course configuration JSON file in `conf.d` should have the following structure:
```json
    {
        "test-123": {
            "SERVER": "https://lms.example.com",
            "CONNECTIONS": 1,
            "AUTH": ["uname", "pwd"],
            "HANDLERS": [
                {
                    "HANDLER": "xqueue_watcher.grader.Grader",
                    "KWARGS": {
                        "grader_root": "/path/to/course/graders/"
                    }
                }
            ]
        }
    }
```

* `test-123`: the name of the queue
* `SERVER`: LMS root URL, with no `/xqueue` suffix and no trailing slash (omit when using `SERVER_REF`)
* `AUTH`: List containing [username, password] of an LMS user in the `xqueue` group (omit when using `SERVER_REF`)
* `SERVER_REF`: name of a server defined in `xqueue_servers.json` (alternative to `SERVER`/`AUTH`)
* `CONNECTIONS`: how many threads to spawn to watch the queue.  Each thread logs in separately, see the [Operator Guide](docs/operators.md#prerequisites) for what that needs on the LMS
* `HANDLERS`: list of callables that will be called for each queue submission
   * `HANDLER`: callable name, see below for Submissions Handler
   * `KWARGS`: optional keyword arguments to apply during instantiation
      * `grader_root`: path to the course directory, eg /path/to/my-course

See the [Operator Guide](docs/operators.md#loggingjson) for `logging.json` documentation.

Submissions Handler
===================

When `xqueue_watcher` detects any new submission, it will be passed to the submission handler for grading. It will instantiate a new handler based on the name configured above, with submission information retrieved
from the LMS. Base graders are defined in `xqueue_watcher`: Grader and JailedGrader (for Python, using CodeJail). If you don't use JailedGrader, you'd have to implement your own Grader by subclassing `xqueue_watcher.grader.Grader`

The payload received from the LMS will be a JSON object that usually looks like the JSON below. Note that "grader" is a required field in the "grader_payload" and must be configured accordingly in Studio.

```json
{
    "student_info": {
        "submission_time": "20210109222647",
        "anonymous_student_id": "6d07814a4ece5cdda54af1558a6dfec0"
    },
    "grader_payload": "{\"grader\": \"relative/path/to/grader.py\"}",
    "student_response": "print \"hello\"\r\n      "
}
```

## Custom Handler
To implement a pull grader:

Subclass `xqueue_watcher.grader.Grader` and override the `grade` method. Then add your grader to the config like `"handler": "my_module.MyGrader"`. The arguments for the `grade` method are:
   * `grader_path`: absolute path to the grader defined for the current problem.
   * `grader_config`: other configuration particular to the problem
   * `student_response`: student-supplied code

Note that `grader_path` is constructed by appending the relative path to the grader from `grader_payload` to the `grader_root` in the configuration JSON. If the handler cannot find a `grader.py` file, it would fail to grade the submission.

## Grading Python submissions with JailedGrader

`xqueue_watcher` provides a few utilities for grading python submissions, including JailedGrader for running python code in a safe environment and grading support utilities.

### JailedGrader
To sandbox python, use [CodeJail](https://github.com/openedx/codejail). In your handler configuration, add:
```json
    "HANDLER": "xqueue_watcher.jailedgrader.JailedGrader",
    "CODEJAIL": {
        "name": "python",
        "python_bin": "/path/to/sandbox/python",
        "user": "sandbox_username"
    }
```
Then, `codejail_python` will automatically be added to the kwargs for your handler. You can then import codejail.jail_code and run `jail_code("python", code...)`. You can define multiple sandboxes and use them as in `jail_code("another-python-version", ...)`

To use JailedGrader, you also need to provide an `answer.py` file on the same folder with the `grader.py` file. `answer.py` contains the correct/reference implementation of the solution to the problem. The grader will run both student submission and `answer.py` and compare the output with each other.

### Grading Support utilities
There are several grading support utilities that make writing `grader.py` for python code easy. Check out
`grader_support/gradelib.py` for the documentation.

- `grader_support.gradelib.Grader`: a base class for creating a new submission grader. Not to be confused with `xqueue-watcher.grader.Grader`. You can add input checks, preprocessors and tests to a Grader object.
- `grader_support.gradelib.Test`: a base class for creating tests for a submission. Usually a submission can be graded with one or a few tests. There are also few useful test functions and classes included, like `InvokeStudentFunctionTest` , `exec_wrapped_code`, etc.
- Preprocessors: utilities to process the raw submission before grading it. `wrap_in_string` is useful for testing code that is not wrapped in a function.
- Input checks: sanity checks before running a submission, eg check `required_string` or `prohibited_string`

Using the provided grader class, your `grader.py` would look something like this:
```python
from grader_support import gradelib
grader = gradelib.Grader()

# invoke student function foo with parameter []
grader.add_test(gradelib.InvokeStudentFunctionTest('foo', []))
```

Or with a pre-processor:
```python
import gradelib

grader = gradelib.Grader()

# execute a raw student code & capture stdout
grader.add_preprocessor(gradelib.wrap_in_string)
grader.add_test(gradelib.ExecWrappedStudentCodeTest({}, "basic test"))
```

You can also write your own test class, processor and input checks.
