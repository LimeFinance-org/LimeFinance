# Annotations / Script inputs

Notice!
This is documentation for v4, which is no longer
actively maintained.
\
For up-to-date documentation, see the [latest version](https://www.tradingview.com/pine-script-docs/welcome).

# Script inputs

The
[input](https://www.tradingview.com/pine-script-reference/v4/#fun_input)
annotation function makes it possible for script users to modify
selected values which the script can then use in its calculation or
logic, without the need to modify the script’s code.

Specific widgets are supplied in the *Settings/Inputs* dialog box for
each type of input. A description of the value as well as
minimum/maximum values and a step increment can also be defined. If the
type of the input variable cannot be inferred at compile time, it can be
explicitly defined using the `type` parameter.

Pine supports the following types of input:

- input.bool,
- input.color,
- input.integer,
- input.float,
- input.string,
- input.symbol,
- input.resolution,
- input.session,
- input.source,
- input.time.

The following examples show how to create each type of input and what
its widget looks like.

## Boolean input

```pine
b = input(title="On/Off", type=input.bool, defval=true)
plot(b ? open : na)
```

![](../../images/Inputs_of_indicator_1.NA05Cnmt_Z10bG4Q.webp)

## Color input

```pine
c = input(title="Color", type=input.color, defval=color.red)
plot(close, color=c)
```

![](../../images/Inputs_of_indicator_8.CI6gCsTy_ZoQrTT.webp)

## Integer input

```pine
i = input(title="Offset", type=input.integer, defval=7, minval=-10, maxval=10)
plot(offset(close, i))
```

![](../../images/Inputs_of_indicator_2.DB8hybRh_Z1fMSoe.webp)

## Float input

```pine
f = input(title="Angle", type=input.float, defval=-0.5, minval=-3.14, maxval=3.14, step=0.2)
plot(sin(f) > 0 ? close : open)
```

![](../../images/Inputs_of_indicator_3.CObK3mH8_2bWTri.webp)

## Symbol and resolution inputs

```pine
sym = input(title="Symbol", type=input.symbol, defval="SPY")
res = input(title="Resolution", type=input.resolution, defval="60")
plot(close, color=color.red)
plot(security(sym, res, close), color=color.green)
```

![](../../images/Inputs_of_indicator_4.Kc8HrKL3_1BmUsb.webp)

The symbol input widget has a built-in *symbol search* which activates
automatically when the ticker’s first characters are typed.

## Session input

```pine
s = input(title="Session", type=input.session, defval="24x7")
plot(time(timeframe.period, s))
```

![](../../images/Inputs_of_indicator_5.BlXSiQ1M_Z2pIseg.webp)

## Source input

```pine
src = input(title="Source", type=input.source, defval=close)
ma = sma(src, 9)
plot(ma)
```

![](../../images/Inputs_of_indicator_6.PbkvFcOz_pX60u.webp)

## Time input

```pine
date = input(title="Date", type=input.time, defval=timestamp("20 Feb 2020 00:00 +0300"))
plot(date)
```

![](../../images/Inputs_of_indicator_9.CNqITOQC_w9J7f.webp)

## Options parameter

The `options` parameter is useful to provide users with a list of
constant values they can choose from using a dropdown menu.

```pine
choice = input(title="Choice", defval="A", options=["A", "B"])
plot(choice == "A" ? close : choice == "B" ? open : na)
```

![](../../images/Inputs_of_indicator_7.CH-r4I-1_1FJzvy.webp)
