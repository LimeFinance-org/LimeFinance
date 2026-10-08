# Concepts / Libraries

Notice!
This is documentation for v5, which is no longer
actively maintained.
\
For up-to-date documentation, see the [latest version](https://www.tradingview.com/pine-script-docs/concepts/libraries).

# Libraries

## Introduction

Pine Script® libraries are publications containing functions that can be
reused in indicators, strategies, or in other libraries. They are useful
to define frequently-used functions so their source code does not have
to be included in every script where they are needed.

A library must be published (privately or publicly) before it can be
used in another script. All libraries are published open-source. Public
scripts can only use public libraries and they must be open-source.
Private scripts or personal scripts saved in the Pine Script Editor can
use public or private libraries. A library can use other libraries, or
even previous versions of itself.

Library programmers should be familiar with Pine Script’s typing
nomenclature, scopes and user-defined functions. If you need to brush up
on qualified types, see the User Manual’s page on the
[Type system](../../language/type-system/index.md). For more
information on user-defined functions and scopes, see the
[User-defined functions](../../language/user-defined-functions/index.md) page.

You can browse the library scripts published publicly by members in
TradingView’s [Community
Scripts](https://www.tradingview.com/scripts/?script_type=libraries).

## Creating a library

A library is a special kind of script that begins with the
[library()](https://www.tradingview.com/pine-script-reference/v5/#fun_library)
declaration statement, rather than
[indicator()](https://www.tradingview.com/pine-script-reference/v5/#fun_indicator)
or
[strategy()](https://www.tradingview.com/pine-script-reference/v5/#fun_strategy).
A library contains exportable
[function](../../language/user-defined-functions/index.md),
[method](../../language/methods/index.md#user-defined-methods),
[UDT](../../language/type-system/index.md#user-defined-types),
and [enum](../../language/type-system/index.md#enum-types) definitions, which constitute the only visible part of the
library when imported by another script. Like other script types,
libraries can also include Pine Script code in their global scopes.
Programmers typically use a library’s global code to demonstrate how
other scripts can use its exported structures.

A library script has a structure like the following, which must include
one or more exportable functions or types:

```pine
//@version=5

// @description <library_description>
library(title, overlay)

<script_code>

//@type <type_description>
//@field <field_name> <field_description>
// ...
export type <UDT_identifier>
    <field_type> <field_name>[ = <value>]
    ...

//@enum <enum_description>
//@field <field_name> <field_description>
// ...
export enum <enum_name>
    <field_name>[ = <field_title>]
    ...

//@function <function_description>
//@param <parameter> <parameter_description>
//@returns <return_value_description>
export <function_name>([simple/series] <parameter_type> <parameter_name> [= <default_value>] [, ...]) =>
    <function_code>

<script_code>
```

Note that:

- The `//@description`, `//@enum`, `//@type`, `@field`,
  `// @function`, `// @param`, and `// @returns`
  [compiler annotations](../../language/script-structure/index.md#compiler-annotations) are optional but we highly recommend you use them. These
  annotations document the library’s code and populate the default
  library description, which authors can use when publishing the
  library.
- The
  [export](https://www.tradingview.com/pine-script-reference/v5/#kw_export)
  keyword is mandatory.
- <parameter_type> is mandatory, contrary to user-defined function
  parameter definitions in indicators or strategies, which are
  typeless.
- <script_code> can be any code one would normally use in an
  indicator, including [inputs](../inputs/index.md).

This is an example library:

```pine
//@version=5

// @description Provides functions calculating the all-time high/low of values.
library("AllTimeHighLow", true)

// @function Calculates the all-time high of a series.
// @param val Series to use (`high` is used if no argument is supplied).
// @returns The all-time high for the series.
export hi(float val = high) =>
    var float ath = val
    ath := math.max(ath, val)

// @function Calculates the all-time low of a series.
// @param val Series to use (`low` is used if no argument is supplied).
// @returns The all-time low for the series.
export lo(float val = low) =>
    var float atl = val
    atl := math.min(atl, val)

plot(hi())
plot(lo())
```

### Library functions

Exported functions and methods have slightly different requirements and constraints compared to non-exported functions.

In exported library function signatures (their first line):

- The [export](https://www.tradingview.com/pine-script-reference/v5/#kw_export) is mandatory.
- The function’s signature must include type keywords to specify the required [type](../../language/type-system/index.md#types) for each parameter.
- Programmers can include either the [simple](https://www.tradingview.com/pine-script-reference/v5/#type_simple) or [series](https://www.tradingview.com/pine-script-reference/v5/#type_series) qualifier keywords to specify the qualified type each parameter accepts. See the [next section](index.md#qualified-type-control) for more information.

Exported library functions have the following constraints:

- They cannot use variables from the library’s global scope except for those with the “const” qualifier, meaning they cannot use global
  variables initialized from script inputs, for example, or globally declared [arrays](../../language/arrays/index.md).
- They cannot include calls to any `input.*()` functions.
- They cannot call `request.*()` functions in their local scopes unless the script includes `dynamic_requests = true` in the [library()](https://www.tradingview.com/pine-script-reference/v5/#fun_library) declaration statement. See [this section](../other-timeframes-and-data/index.md#dynamic-requests) of the [Other timeframes and data](../other-timeframes-and-data/index.md) page to learn more about *dynamic requests*.

Library functions always return “simple” or “series” results. Consequently, scripts cannot use their returned values in locations requiring “const” or “input” values. For example, a library function cannot calculate an argument for the `show_last` parameter in a [plot()](https://www.tradingview.com/pine-script-reference/v5/#fun_plot) call because the parameter requires an “input int” qualified type.

### Qualified type control

The qualified types of arguments supplied in calls to library functions
are autodetected based on how each argument is used inside the function.
If the argument can be used as a “series”, it is qualified as such. If
it cannot, an attempt is made with the “simple” type qualifier. This
explains why this code:

```pine
export myEma(int x) =>
    ta.ema(close, x)
```

will work when called using `myCustomLibrary.myEma(20)`, even though
[ta.ema()](https://www.tradingview.com/pine-script-reference/v5/#fun_ta%7Bdot%7Dema)‘s
`length` parameter requires a “simple int” argument. When the Pine
Script compiler detects that a “series” length cannot be used with
[ta.ema()](https://www.tradingview.com/pine-script-reference/v5/#fun_ta%7Bdot%7Dema),
it tries the “simple” qualifier, which in this case is allowed.

While library functions cannot return “const” or “input” values,
they can be written to produce “simple” results. This makes them
useful in more contexts than functions returning “series” results, as
some built-in functions do not allow “series” arguments. For example,
[request.security()](https://www.tradingview.com/pine-script-reference/v5/#fun_request%7Bdot%7Dsecurity)
requires a “simple string” argument for its `symbol` parameter when a script does not allow [dynamic requests](../other-timeframes-and-data/index.md#dynamic-requests). If we wrote a
library function to assemble the argument to `symbol` in the following
way, the function’s result would not work with a non-dynamic `request.*()` call because it is of the “series
string” qualified type:

```pine
export makeTickerid(string prefix, string ticker) =>
    prefix + ":" + ticker
```

However, by restricting the parameter qualifiers to “simple”, we can
force the function to yield a “simple” result. We can achieve this by
prefixing the parameters’ type with the
[simple](https://www.tradingview.com/pine-script-reference/v5/#type_simple)
keyword:

```pine
export makeTickerid(simple string prefix, simple string ticker) =>
    prefix + ":" + ticker
```

Note that for the function to return a “simple” value, no “series”
values can be used in its calculation; otherwise the result will be a
“series” value.

One can also use the
[series](https://www.tradingview.com/pine-script-reference/v5/#type_simple)
keyword to prefix the type of a library function parameter. However,
because arguments are qualified as “series” by default, using the
[series](https://www.tradingview.com/pine-script-reference/v5/#type_simple)
modifier is redundant.

### User-defined types and objects

Libraries can export [user-defined types (UDTs)](../../language/type-system/index.md#user-defined-types), and library functions can return [objects](../../language/objects/index.md) of these types.

To export a UDT, prefix its definition with the
[export](https://www.tradingview.com/pine-script-reference/v5/#kw_export)
keyword, similar to exporting a function:

```pine
//@version=5
library("Point")

export type point
    int x
    float y
    bool isHi
    bool wasBreached = false
```

A script importing that library and creating an
[object](../../language/objects/index.md) of its `point` UDT
would look somewhat like this:

```pine
//@version=5
indicator("")
import userName/Point/1 as pt
newPoint = pt.point.new()
```

Note that:

- This code won’t compile because no “Point” library is published,
  and the script doesn’t display anything.
- `userName` would need to be replaced by the TradingView user name of
  the library’s publisher.
- We use the built-in `new()` method to create an object from the
  `point` UDT.
- We prefix the reference to the library’s `point` UDT with the `pt`
  alias defined in the
  [import](https://www.tradingview.com/pine-script-reference/v5/#kw_import)
  statement, just like we would when using a function from an imported
  library.

A library **must** export a
[UDT](../../language/type-system/index.md#user-defined-types) if
any exported functions or methods accept or return an
[object](../../language/objects/index.md) of that type, or if
the fields of another exported
[UDT](../../language/type-system/index.md#user-defined-types)
accept an instance of the type.

When a library only uses a
[UDT](../../language/type-system/index.md#user-defined-types)
internally, it does not need to export the type. The following library
uses the `point` type internally, but it only exports the `drawPivots()`
function, which does not have a parameter of the `point` type or return
a `point` [object](../../language/objects/index.md):

```pine
//@version=5
library("PivotLabels", true)

// We use this `point` UDT in the library, but it does NOT require exporting because
//   1. The exported function's parameters do not use the UDT.
//   2. The exported function does not return a UDT result.
type point
    int x
    float y
    bool isHi
    bool wasBreached = false

fillPivotsArray(qtyLabels, leftLegs, rightLegs) =>
    // Create an array of the specified qty of pivots to maintain.
    var pivotsArray = array.new<point>(math.max(qtyLabels, 0))

    // Detect pivots.
    float pivotHi = ta.pivothigh(leftLegs, rightLegs)
    float pivotLo = ta.pivotlow(leftLegs, rightLegs)

    // Create a new `point` object when a pivot is found.
    point foundPoint = switch
        pivotHi => point.new(time[rightLegs], pivotHi, true)
        pivotLo => point.new(time[rightLegs], pivotLo, false)
        => na

    // Add new pivot info to the array and remove the oldest pivot.
    if not na(foundPoint)
        array.push(pivotsArray, foundPoint)
        array.shift(pivotsArray)

    array<point> result = pivotsArray

detectBreaches(pivotsArray) =>
    // Detect breaches.
    for [i, eachPoint] in pivotsArray
        if not na(eachPoint)
            if not eachPoint.wasBreached
                bool hiWasBreached =     eachPoint.isHi and high[1] <= eachPoint.y and high > eachPoint.y
                bool loWasBreached = not eachPoint.isHi and low[1]  >= eachPoint.y and low  < eachPoint.y
                if hiWasBreached or loWasBreached
                    // This pivot was breached; change its `wasBreached` field.
                    point p = array.get(pivotsArray, i)
                    p.wasBreached := true
                    array.set(pivotsArray, i, p)

drawLabels(pivotsArray) =>
    for eachPoint in pivotsArray
        if not na(eachPoint)
            label.new(
              eachPoint.x,
              eachPoint.y,
              str.tostring(eachPoint.y, format.mintick),
              xloc.bar_time,
              color = eachPoint.wasBreached ? color.gray : eachPoint.isHi ? color.teal : color.red,
              style = eachPoint.isHi ? label.style_label_down: label.style_label_up,
              textcolor = eachPoint.wasBreached ? color.silver : color.white)

// @function        Displays a label for each of the last `qtyLabels` pivots.
//                  Colors high pivots in green, low pivots in red, and breached pivots in gray.
// @param qtyLabels (simple int) Quantity of last labels to display.
// @param leftLegs  (simple int) Left pivot legs.
// @param rightLegs (simple int) Right pivot legs.
// @returns         Nothing.
export drawPivots(int qtyLabels, int leftLegs, int rightLegs) =>
    // Gather pivots as they occur.
    pointsArray = fillPivotsArray(qtyLabels, leftLegs, rightLegs)

    // Mark breached pivots.
    detectBreaches(pointsArray)

    // Draw labels once.
    if barstate.islastconfirmedhistory
        drawLabels(pointsArray)

// Example use of the function.
drawPivots(20, 10, 5)
```

If the TradingView user published the above library, it could be used
like this:

```pine
//@version=5
indicator("")
import TradingView/PivotLabels/1 as dpl
dpl.drawPivots(20, 10, 10)
```

### Enum types

Libraries can also export
[enum types](../../language/type-system/index.md#enum-types), allowing other scripts to import sets of predefined, named
values that help control the values accepted by variables, conditional
expressions, and
[collections](../../language/type-system/index.md#collections).

For example, this library exports a `State` enum with three fields
representing distinct signal states: `long`, `short`, and `neutral`.
These fields represent the *possible values* a variable, expression, or
collection of the
[enum type](../../language/type-system/index.md#enum-types) can take on:

```pine
//@version=5
library("Signal")

//@enum           An enumeration of named signal states.
//@field long     Represents a "Long" signal.
//@field short    Represents a "Short" signal.
//@field neutral  Represents a "Neutral" signal.
export enum State
    long    = "Long"
    short   = "Short"
    neutral = "Neutral"
```

A script that imports this library can use the members (values) of the
`State` enum as named states in its logic. Here, we show a simple,
hypothetical script that imports the “Signal” library published by the
`userName` user and uses the `Signal.State` enum to assign one of three
possible values to a `mySignal` variable:

```pine
//@version=5
indicator("")

import userName/Signal/1 as Signal

// Calculate the median and quarter range values.
float medianValue = ta.median(close, 100)
float rangeValue  = ta.range(close, 100) * 0.25
// Calculate upper and lower channel values.
float upper = medianValue + rangeValue
float lower = medianValue - rangeValue

//@variable Returns `Signal.State.long`, `Signal.State.short`, or `Signal.State.neutral` based on the price action.
Signal.State mySignal = switch
    close > upper => Signal.State.long
    close < lower => Signal.State.short
    =>               Signal.State.neutral

plot(close, color = mySignal == Signal.State.long ? color.green : mySignal == Signal.State.short ? color.red : na)
```

Similar to exporting [UDTs](index.md#user-defined-types-and-objects), a library **must** export an enum when its exported
functions or methods accept or return the
[enum’s](../../language/enums/index.md) members, or when the
fields of an exported
[UDT](../../language/type-system/index.md#user-defined-types)
accept values of that
[enum type](../../language/type-system/index.md#enum-types).

## Publishing a library

Before you or other Pine Script programmers can reuse any library, it
must be published. If you want to share your library with all
TradingViewers, publish it publicly. To use it privately, use a private
publication. As with indicators or strategies, the active chart when you
publish a library will appear in both its widget (the small placeholder
denoting libraries in the TradingView scripts stream) and script page
(the page users see when they click on the widget).

Private libraries can be used in public Protected or Invite-only
scripts.

After adding our example library to the chart and setting up a clean
chart showing our library plots the way we want them, we use the Pine
Editor’s “Publish Script” button. The “Publish Library” window
comes up:

![image](../../images/Libraries-CreatingALibrary-PublishWindow.DrHv_-QJ_2ra4Nl.webp)

Note that:

- We leave the library’s title as is (the `title` argument in our
  [library()](https://www.tradingview.com/pine-script-reference/v5/#fun_library)
  declaration statement is used as the default). While you can change
  the publication’s title, it is preferable to keep its default value
  because the `title` argument is used to reference imported libraries
  in the
  [import](https://www.tradingview.com/pine-script-reference/v5/#kw_import)
  statement. It makes life easier for library users when your
  publication’s title matches the actual name of the library.
- A default description is built from the
  [compiler annotations](../../language/script-structure/index.md#compiler-annotations) we used in our library. We will publish the library
  wihout retouching it.
- We chose to publish our library publicly, so it will be visible to
  all TradingViewers.
- We do not have the possibility of selecting a visibility type other
  than “Open” because libraries are always open-source.
- The list of categories for libraries is different than for
  indicators and strategies. We have selected the “Statistics and
  Metrics” category.
- We have added some custom tags: “all-time”, “high” and “low”.

The intended users of public libraries being other Pine programmers; the
better you explain and document your library’s functions, the more
chances others will use them. Providing examples demonstrating how to
use your library’s functions in your publication’s code will also
help.

### House Rules

Pine libraries are considered “public domain” code in our [House Rules
on Script
Publishing](https://www.tradingview.com/support/solutions/43000590599),
which entails that permission is not required from their author if you
call their functions or reuse their code in your open-source scripts.
However, if you intend to reuse code from a Pine Script library’s
functions in a public protected or invite-only publication, explicit
permission for reuse in that form is required from its author.

Whether using a library’s functions or reusing its code, you must
credit the author in your publication’s description. It is also good
form to credit in open-source comments.

## Using a library

Using a library from another script (which can be an indicator, a
strategy or another library), is done through the
[import](https://www.tradingview.com/pine-script-reference/v5/#kw_import)
statement:

```pine
import <username>/<libraryName>/<libraryVersion> [as <alias>]
```

where:

- The <username>/<libraryName>/<libraryVersion> path will
  uniquely identify the library.
- The <libraryVersion> must be specified explicitly. To ensure the
  reliability of scripts using libraries, there is no way to
  automatically use the latest version of a library. Every time a
  library update is published by its author, the library’s version
  number increases. If you intend to use the latest version of the
  library, the <libraryVersion> value will require updating in the
  [import](https://www.tradingview.com/pine-script-reference/v5/#kw_import)
  statement.
- The `as <alias>` part is optional. When used, it defines the
  namespace that will refer to the library’s functions. For example,
  if you import a library using the `allTime` alias as we do in the
  example below, you will refer to that library’s functions as
  `allTime.<function_mame>()`. When no alias is defined, the
  library’s name becomes its namespace.

To use the library we published in the previous section, our next script
will require an
[import](https://www.tradingview.com/pine-script-reference/v5/#kw_import)
statement:

```pine
import PineCoders/AllTimeHighLow/1 as allTime
```

As you type the user name of the library’s author, you can use the
Editor’s `ctrl` +
`space` / `cmd` “Auto-complete”
command to display a popup providing selections that match the available
libraries:

![image](../../images/Libraries-UsingALibrary-1.PrDno7wM_2eHqS.webp)

This is an indicator that reuses our library:

```pine
//@version=5
indicator("Using AllTimeHighLow library", "", true)
import PineCoders/AllTimeHighLow/1 as allTime

plot(allTime.hi())
plot(allTime.lo())
plot(allTime.hi(close))
```

Note that:

- We have chosen to use the “allTime” alias for the library’s
  instance in our script. When typing that alias in the Editor, a
  popup will appear to help you select the particular function you
  want to use from the library.
- We use the library’s `hi()` and `lo()` functions without an
  argument, so the default
  [high](https://www.tradingview.com/pine-script-reference/v5/#var_high)
  and
  [low](https://www.tradingview.com/pine-script-reference/v5/#var_low)
  built-in variables will be used for their series, respectively.
- We use a second call to `allTime.hi()`, but this time using
  [close](https://www.tradingview.com/pine-script-reference/v5/#var_close)
  as its argument, to plot the highest
  [close](https://www.tradingview.com/pine-script-reference/v5/#var_close)
  in the chart’s history.
