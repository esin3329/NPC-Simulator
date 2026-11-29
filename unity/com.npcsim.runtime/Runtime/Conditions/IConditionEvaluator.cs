namespace NpcSim
{
    /// <summary>Decides whether one condition holds. All conditions of an option are combined with AND.</summary>
    public interface IConditionEvaluator
    {
        bool Evaluate(Condition c, INpcVariables vars);
    }
}
