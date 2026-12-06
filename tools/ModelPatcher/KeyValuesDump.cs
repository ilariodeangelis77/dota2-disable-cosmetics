using System.Globalization;
using System.Text;
using ValveKeyValue;

namespace Dota2CosmeticDisabler.ModelPatcher;

/// <summary>
/// Writes a deterministic text form of a KeyValues tree so that two trees can
/// be compared for equality. Every node records its flag, collections keep
/// their key order, and floating-point values use round-trip formatting.
/// Integers and floating-point numbers compare by value whatever their stored
/// width, as the previous library's text writer did; every other value also
/// compares by type.
/// </summary>
internal static class KeyValuesDump
{
    public static string Write(KVObject value)
    {
        var builder = new StringBuilder();
        Append(builder, value);
        return builder.ToString();
    }

    private static void Append(StringBuilder builder, KVObject value)
    {
        if (IsInteger(value.ValueType))
        {
            // Compilers store the same integer field at different widths and
            // signedness in different models, so integers compare by value.
            builder
                .Append("int:")
                .Append((int)value.Flag)
                .Append(':')
                .Append(Convert.ToDecimal(value, CultureInfo.InvariantCulture)
                    .ToString(CultureInfo.InvariantCulture));
            return;
        }
        if (value.ValueType is KVValueType.FloatingPoint or KVValueType.FloatingPoint64)
        {
            var number = value.ValueType == KVValueType.FloatingPoint
                ? (double)(float)value
                : (double)value;
            builder
                .Append("flt:")
                .Append((int)value.Flag)
                .Append(':')
                .Append(number.ToString("R", CultureInfo.InvariantCulture));
            return;
        }
        builder
            .Append((int)value.ValueType)
            .Append(':')
            .Append((int)value.Flag)
            .Append(':');
        switch (value.ValueType)
        {
            case KVValueType.Collection:
                builder.Append('{');
                foreach (var child in value.Children)
                {
                    AppendString(builder, child.Key);
                    builder.Append('=');
                    Append(builder, child.Value);
                    builder.Append(';');
                }
                builder.Append('}');
                break;
            case KVValueType.Array:
                builder.Append('[');
                foreach (var item in value.Values)
                {
                    Append(builder, item);
                    builder.Append(';');
                }
                builder.Append(']');
                break;
            case KVValueType.Null:
                break;
            case KVValueType.BinaryBlob:
                builder.Append(Convert.ToHexString(value.AsBlob()));
                break;
            case KVValueType.String:
                AppendString(builder, (string)value);
                break;
            default:
                builder.Append(value.ToString(CultureInfo.InvariantCulture));
                break;
        }
    }

    private static bool IsInteger(KVValueType type) => type
        is KVValueType.Int16
        or KVValueType.Int32
        or KVValueType.Int64
        or KVValueType.UInt16
        or KVValueType.UInt32
        or KVValueType.UInt64;

    private static void AppendString(StringBuilder builder, string? text)
    {
        if (text is null)
        {
            builder.Append('~');
            return;
        }
        builder.Append(text.Length).Append('"').Append(text).Append('"');
    }
}
